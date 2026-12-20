import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from agokit.workspace_trial import workspace_trial


class FakeActor:
    """既存 ACP セッションアダプタの代役。turn 呼出し回数と引数を記録する。"""

    def __init__(self, name, deny=False):
        self.name = name
        self.deny = deny
        self.prompts = []

    async def turn(self, prompt):
        self.prompts.append(prompt)
        if self.deny:
            raise PermissionError("denied by test")
        return "ack"


def _field(result, key):
    if isinstance(result, dict):
        return result.get(key)
    return getattr(result, key, None)


def _trial(actor_name="alice"):
    return {"project": "p", "id": "t1", "actor": actor_name, "read_only": False}


class WorkspaceTrialFailureTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self._tmp.name).resolve() / "p"
        self.cwd.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, **kwargs):
        args = {
            "cwd": self.cwd,
            "request": "request.md",
            "inputs": [],
            "output": "out/result.md",
            "trial": _trial(),
            "actor": FakeActor("alice"),
        }
        args.update(kwargs)
        return asyncio.run(workspace_trial(**args))

    def test_permission_denied_holds_without_retry(self):
        actor = FakeActor("alice", deny=True)
        (self.cwd / "out").mkdir()
        self.assertEqual(self._run(actor=actor)["reason"], "read_denied")
        self.assertEqual(len(actor.prompts), 1, "権限拒否後に反復してはならない")

    def test_read_and_submit(self):
        import json

        (self.cwd / "out").mkdir()

        class Actor(FakeActor):
            async def turn(inner, prompt):
                data = json.loads((self.cwd / "request.md").read_text())
                self.assertNotIn(data["receipt"], prompt)
                self.assertNotIn(data["challenge"], prompt)
                inner.prompts.append(prompt)
                if len(inner.prompts) == 1:
                    return data["receipt"]
                (self.cwd / "out/result.md").write_text(data["challenge"])
                return "OK"

        actor = Actor("alice")
        self.assertEqual(self._run(actor=actor)["decision"], "pass")
        self.assertEqual(
            self._run(actor=actor, request="other", output="other")["decision"], "hold"
        )
        self.assertEqual(len(actor.prompts), 2)

    def test_read_only(self):
        import json

        class Reader(FakeActor):
            async def turn(inner, prompt):
                data = json.loads((self.cwd / "request.md").read_text())
                self.assertNotIn("challenge", data)
                return data["receipt"]

        self.assertEqual(
            self._run(actor=Reader("alice"), trial=dict(_trial(), read_only=True))["decision"],
            "pass",
        )

    def test_wrong_project(self):
        self.assertEqual(self._run(trial=dict(_trial(), project="other"))["reason"], "project")

    def test_deny_write_or_bad_content(self):
        import json

        (self.cwd / "out").mkdir()

        class Actor(FakeActor):
            async def turn(inner, prompt):
                inner.prompts.append(prompt)
                if len(inner.prompts) == 1:
                    return json.loads((self.cwd / req).read_text())["receipt"]
                if inner.deny:
                    raise PermissionError
                (self.cwd / "out/result.md").write_text("wrong")
                return "OK"

        for req, denied, expected in [("a", True, "write_denied"), ("b", False, "write_mismatch")]:
            agent = Actor("alice", denied)
            result = self._run(request=req, trial=dict(_trial(), id=req), actor=agent)
            self.assertEqual(result["reason"], expected)
            self.assertEqual(len(agent.prompts), 2)

    def test_actor_mismatch_holds(self):
        result = self._run(actor=FakeActor("bob"))
        self.assertEqual(_field(result, "decision"), "hold")
        self.assertTrue(_field(result, "reason"))

    def test_existing_output_holds_and_is_not_overwritten(self):
        target = self.cwd / "out" / "result.md"
        target.parent.mkdir(parents=True)
        target.write_text("previous", encoding="utf-8")
        result = self._run()
        self.assertEqual(_field(result, "decision"), "hold")
        self.assertTrue(_field(result, "reason"))
        self.assertEqual(target.read_text(encoding="utf-8"), "previous")

    def test_parent_traversal_output_holds(self):
        result = self._run(output="../escape.md")
        self.assertEqual(_field(result, "decision"), "hold")
        self.assertFalse((self.cwd.parent / "escape.md").exists())

    def test_absolute_output_path_holds(self):
        outside = Path(self._tmp.name) / "abs.md"
        result = self._run(output=str(outside))
        self.assertEqual(_field(result, "decision"), "hold")
        self.assertFalse(outside.exists())

    def test_symlink_escape_holds(self):
        outside_dir = Path(self._tmp.name) / "outside"
        outside_dir.mkdir()
        link = self.cwd / "link"
        try:
            os.symlink(outside_dir, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink を作成できない環境")
        result = self._run(output="link/result.md")
        self.assertEqual(_field(result, "decision"), "hold")
        self.assertFalse((outside_dir / "result.md").exists())


if __name__ == "__main__":
    unittest.main()
