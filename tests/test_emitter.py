"""emit(spec) -> bytes の単体契約試験。実装は読まず、契約のみから作成した。"""

import ast
import asyncio
import builtins
import os
import tempfile
import unittest
from unittest import mock

from agokit.emitter import emit


def make_spec():
    return {
        "name": "wf",
        "version": "1",
        "start": "a",
        "steps": {
            "a": {"role": "r1", "kind": "work", "choices": {"ok": "b", "ng": "$end"}},
            "b": {"role": "r2", "kind": "order", "choices": {"done": "$end"}},
        },
    }


def make_chain():
    return {
        "name": "chain",
        "version": "1",
        "start": "a",
        "steps": {
            "a": {"role": "r1", "kind": "work", "choices": {"ok": "b"}},
            "b": {"role": "r2", "kind": "consult", "choices": {"ok": "c"}},
            "c": {"role": "r3", "kind": "order", "choices": {"done": "$end"}},
        },
    }


def make_loop(limit=None):
    step = {"role": "r1", "kind": "work", "choices": {"again": "a", "stop": "$end"}}
    if limit is not None:
        step["limit"] = limit
    return {"name": "loop", "version": "1", "start": "a", "steps": {"a": step}}


class FakeCtx:
    def __init__(self, replies):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.calls = []

    async def extend(self, index):
        raise ValueError("step limit")

    async def consult(self, step, role, text):
        return self._reply("consult", step, role, text)

    async def run(self, step, role, text):
        return self._reply("run", step, role, text)

    def _reply(self, method, step, role, text):
        self.calls.append((method, step, role, text))
        return self.replies[step].pop(0)


def execute(code, ctx, task="T"):
    # 組込みは ValueError だけに制限して exec する
    ns = {"__builtins__": {"ValueError": ValueError}}
    exec(compile(code.decode("utf-8"), "<emitted>", "exec"), ns)  # noqa: S102 - isolated test of generated entry
    return asyncio.run(ns["run"](ctx, task))


class EmitContractTest(unittest.TestCase):
    def test_bytes_utf8_compile_and_parse(self):
        code = emit(make_spec())
        self.assertIsInstance(code, bytes)
        src = code.decode("utf-8")
        compile(src, "<emitted>", "exec")
        ast.parse(src)

    def test_same_spec_gives_same_bytes(self):
        self.assertEqual(emit(make_spec()), emit(make_spec()))

    def test_no_import_and_only_valueerror_builtin(self):
        tree = ast.parse(emit(make_spec()).decode("utf-8"))
        self.assertFalse(any(isinstance(n, (ast.Import, ast.ImportFrom)) for n in ast.walk(tree)))
        used = {
            n.id
            for n in ast.walk(tree)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and hasattr(builtins, n.id)
        }
        self.assertLessEqual(used, {"ValueError"})

    def test_async_run_signature(self):
        tree = ast.parse(emit(make_spec()).decode("utf-8"))
        runs = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "run"]
        self.assertEqual(len(runs), 1)
        self.assertEqual([a.arg for a in runs[0].args.args], ["ctx", "task"])

    def test_kind_selects_ctx_method_and_passes_value_forward(self):
        ctx = FakeCtx({"a": [("ok", "va")], "b": [("ok", "vb")], "c": [("done", "vc")]})
        result = execute(emit(make_chain()), ctx)
        self.assertEqual(
            ctx.calls,
            [
                ("consult", "a", "r1", "T"),
                ("consult", "b", "r2", "va"),
                ("run", "c", "r3", "vb"),
            ],
        )
        self.assertEqual(result, "vc")

    def test_end_returns_value(self):
        ctx = FakeCtx({"a": [("ng", "final")]})
        self.assertEqual(execute(emit(make_spec()), ctx), "final")
        self.assertEqual(len(ctx.calls), 1)

    def test_branch_selected_and_transitions(self):
        ctx = FakeCtx({"a": [("ok", "va")], "b": [("done", "vb")]})
        self.assertEqual(execute(emit(make_spec()), ctx), "vb")
        self.assertEqual([c[1] for c in ctx.calls], ["a", "b"])

    def test_unknown_choice_raises(self):
        ctx = FakeCtx({"a": [("zzz", "x")]})
        with self.assertRaises(ValueError):
            execute(emit(make_spec()), ctx)

    def test_default_limit_allows_32_and_rejects_33(self):
        ok = FakeCtx({"a": [("again", "v")] * 31 + [("stop", "s")]})
        self.assertEqual(execute(emit(make_loop()), ok), "s")
        self.assertEqual(len(ok.calls), 32)
        over = FakeCtx({"a": [("again", "v")] * 40})
        with self.assertRaises(ValueError):
            execute(emit(make_loop()), over)
        # 前提: 33 回目は ctx を呼ぶ前に超過として検出される
        self.assertEqual(len(over.calls), 32)

    def test_explicit_limit(self):
        over = FakeCtx({"a": [("again", "v")] * 5})
        with self.assertRaises(ValueError):
            execute(emit(make_loop(limit=2)), over)
        self.assertEqual(len(over.calls), 2)

    def test_japanese_and_symbol_step_names(self):
        name = "審査/ｱ \"'\\\n{x}"
        choice = "承認→完了"
        back = "差戻し'\""
        spec = {
            "name": "jp",
            "version": "1",
            "start": name,
            "steps": {
                name: {"role": "役割 #1", "kind": "work", "choices": {choice: "$end", back: name}}
            },
        }
        ctx = FakeCtx({name: [(back, "v1"), (choice, "end")]})
        self.assertEqual(execute(emit(spec), ctx), "end")
        self.assertEqual(
            ctx.calls,
            [
                ("consult", name, "役割 #1", "T"),
                ("consult", name, "役割 #1", "v1"),
            ],
        )

    def test_emit_creates_no_files(self):
        before = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                with mock.patch("builtins.open", side_effect=AssertionError("file open")):
                    emit(make_spec())
                self.assertEqual(os.listdir(d), [])
            finally:
                os.chdir(before)


if __name__ == "__main__":
    unittest.main()
