from concurrent.futures import ThreadPoolExecutor

from test_cli import OrganizationCase

from agokit.configuration import snapshot
from agokit.ledger import connect, now
from agokit.operations import OperationService, control
from agokit.organization import Organization


class OperationsTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.org = Organization.load(self.root)

    def enable(self):
        with connect(self.org) as db:
            self.org = snapshot(self.org)[0]
            OperationService(db).configure(self.org.root.name)

    def test_legacy(self):
        self.assertNotIn("generation", self.run_cli("status"))
        self.assertIn("単発", self.run_cli("start", error=True))
        self.start()

    def test_generation(self):
        self.enable()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda k: control(self.org, "start", k), ["a", "b"]))
        self.assertEqual([x["generation"] for x in results], [1, 1])
        first = self.run_cli("stop", "--generation", "1", "--command-id", "c")
        self.assertEqual(first["state"], "closed")
        self.assertEqual(self.run_cli("start")["generation"], 2)
        self.assertEqual(first, self.run_cli("stop", "--generation", "1", "--command-id", "c"))
        self.assertIn("操作 ID", self.run_cli("start", "--command-id", "c", error=True))
        self.assertIn("世代", self.run_cli("stop", "--generation", "1", error=True))
        self.assertEqual(self.run_cli("status")["state"], "open")

    def test_closing(self):
        self.enable()
        self.run_cli("start")
        with connect(self.org) as db:
            for state in ("reserved", "sending"):
                db.db.execute(
                    "INSERT INTO operation_calls(id,generation,kind,state,started) VALUES (?,1,'ask',?,?)",
                    (state, state, now()),
                )
        result = self.run_cli("stop", "--wait", "0.01", exit_code=2)
        self.assertEqual(result["state"], "closing")
        self.assertEqual(len(result["pending"]["calls"]), 1)
        self.assertIn("終了処理", self.run_cli("start", error=True))
        with connect(self.org) as db:
            db.db.execute("UPDATE operation_calls SET state='unknown' WHERE id='sending'")
        result = self.run_cli("stop")
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["pending"]["calls"][0]["state"], "unknown")
