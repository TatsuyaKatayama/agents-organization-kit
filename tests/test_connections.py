"""Contract tests for agokit.connections. Independent of the implementation."""

import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agokit.connections import ConnectionRegistry, configuration_lock

MACHINE = "m1"
SESSION = "s1"
SHA = "a" * 64
REASONS = {"missing", "unreadable", "version_mismatch", "sha256_mismatch", "conflict", "denied"}


@dataclass(frozen=True)
class Item:
    name: str
    version: str
    sha256: str


ITEM = Item("agent-a", "1.2.0", SHA)
GOOD = {"version": "1.2.0", "sha256": SHA}


class Approval:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error

    def latest_active(self, machine, name):
        if self.error is not None:
            raise self.error
        return self.result


class FakeDriver:
    def __init__(self):
        self.opened = []
        self.closed = []
        self.close_errors = []

    def open(self, machine, item):
        handle = SimpleNamespace(machine=machine, item=item)
        self.opened.append(handle)
        return handle

    def close(self, handle):
        if self.close_errors:
            raise self.close_errors.pop(0)
        self.closed.append(handle)


class ConnectionContractTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.org = SimpleNamespace(base=Path(tmp.name))
        self.driver = FakeDriver()
        self.registry = ConnectionRegistry(self.org, self.driver)

    def reconnect(self, approval, item=ITEM, session=SESSION):
        return self.registry.reconnect(MACHINE, item, session, approval)

    def assertHold(self, result, reason):
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(result["reason"], reason)
        self.assertIn(reason, REASONS)
        self.assertEqual(self.driver.opened, [])

    # 正常
    def test_unchanged_files_and_registry(self):
        from hashlib import sha256

        from agokit.intake import claim_file

        paths = [self.org.base / name for name in ("settings", "common", "individual", "saved")]
        for path in paths:
            path.write_bytes(path.name.encode())

        def hashes():
            return [sha256(p.read_bytes()).hexdigest() for p in paths]

        before = hashes()
        first = self.reconnect(Approval(GOOD))
        self.assertEqual(first["kind"], "first")
        state = self.registry._registry.copy()
        for bad in ({**GOOD, "version": "old"}, {**GOOD, "sha256": "b" * 64}):
            self.assertEqual(self.reconnect(Approval(bad))["decision"], "hold")
            self.assertEqual(self.registry._registry, state)
            self.assertEqual(hashes(), before)
        with claim_file(self.org, "setup-application"):
            self.assertEqual(self.reconnect(Approval(GOOD))["reason"], "conflict")
        self.assertEqual(self.registry._registry, state)
        self.assertEqual(
            self.registry.cancel(MACHINE, ITEM, SESSION, first["connection_id"])["decision"], "pass"
        )
        self.assertEqual(hashes(), before)
        self.assertEqual(self.reconnect(Approval(GOOD))["kind"], "reconnect")

    def test_matching_approval_passes_and_opens_once(self):
        result = self.reconnect(Approval(GOOD))
        self.assertEqual(result["decision"], "pass")
        self.assertIsInstance(result["connection_id"], str)
        uuid.UUID(result["connection_id"])
        self.assertEqual(len(self.driver.opened), 1)

    def test_each_connection_gets_distinct_id(self):
        first = self.reconnect(Approval(GOOD))
        second = self.reconnect(Approval(GOOD))
        self.assertNotEqual(first["connection_id"], second["connection_id"])

    # 異常: 欠落・読取不能・版/SHA不一致
    def test_missing_approval_holds_without_connecting(self):
        self.assertHold(self.reconnect(Approval(None)), "missing")

    def test_unreadable_approval_holds_without_connecting(self):
        self.assertHold(self.reconnect(Approval(error=OSError("read failed"))), "unreadable")

    def test_version_mismatch_holds_without_connecting(self):
        approval = Approval({"version": "1.1.0", "sha256": SHA})
        self.assertHold(self.reconnect(approval), "version_mismatch")

    def test_sha256_mismatch_holds_without_connecting(self):
        approval = Approval({"version": "1.2.0", "sha256": "b" * 64})
        self.assertHold(self.reconnect(approval), "sha256_mismatch")

    # 境界・競合
    def test_held_configuration_lock_causes_conflict(self):
        with configuration_lock(self.org, MACHINE, ITEM.name):
            result = self.reconnect(Approval(GOOD))
        self.assertHold(result, "conflict")

    def test_nested_claim_on_same_key_raises_oserror(self):
        with (
            configuration_lock(self.org, MACHINE, ITEM.name),
            self.assertRaises(OSError),
            configuration_lock(self.org, MACHINE, ITEM.name),
        ):
            pass

    def test_lock_released_after_normal_exit_allows_reconnect(self):
        with configuration_lock(self.org, MACHINE, ITEM.name):
            pass
        self.assertEqual(self.reconnect(Approval(GOOD))["decision"], "pass")

    def test_lock_released_after_exception(self):
        with self.assertRaises(RuntimeError), configuration_lock(self.org, MACHINE, ITEM.name):
            raise RuntimeError("boom")
        with configuration_lock(self.org, MACHINE, ITEM.name):
            pass

    def test_hold_does_not_keep_lock(self):
        self.reconnect(Approval(None))
        with configuration_lock(self.org, MACHINE, ITEM.name):
            pass

    # 取消
    def test_cancel_same_session_closes_connection(self):
        opened = self.reconnect(Approval(GOOD))
        result = self.registry.cancel(MACHINE, ITEM, SESSION, opened["connection_id"])
        self.assertEqual(result["decision"], "pass")
        self.assertEqual(self.driver.closed, self.driver.opened)

    def test_cancel_other_session_is_denied(self):
        opened = self.reconnect(Approval(GOOD))
        result = self.registry.cancel(MACHINE, ITEM, "other-session", opened["connection_id"])
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(result["reason"], "denied")
        self.assertEqual(self.driver.closed, [])

    def test_cancel_unknown_connection_holds(self):
        result = self.registry.cancel(MACHINE, ITEM, SESSION, str(uuid.uuid4()))
        self.assertEqual(result["decision"], "hold")
        self.assertEqual(self.driver.closed, [])

    def test_close_failure_holds_and_retry_can_pass(self):
        opened = self.reconnect(Approval(GOOD))
        self.driver.close_errors.append(RuntimeError("network"))
        first = self.registry.cancel(MACHINE, ITEM, SESSION, opened["connection_id"])
        self.assertEqual(first["decision"], "hold")
        self.assertEqual(self.driver.closed, [])
        second = self.registry.cancel(MACHINE, ITEM, SESSION, opened["connection_id"])
        self.assertEqual(second["decision"], "pass")
        self.assertEqual(len(self.driver.closed), 1)

    def test_ledger_is_memory_only_per_registry_object(self):
        opened = self.reconnect(Approval(GOOD))
        other = ConnectionRegistry(self.org, self.driver)
        result = other.cancel(MACHINE, ITEM, SESSION, opened["connection_id"])
        self.assertNotEqual(result["decision"], "pass")
        self.assertEqual(self.driver.closed, [])


if __name__ == "__main__":
    unittest.main()
