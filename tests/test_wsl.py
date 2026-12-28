import asyncio
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import PureWindowsPath
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from acp import PROTOCOL_VERSION
from test_cli import OrganizationCase

from agokit import dispatch, harness, wsl
from agokit.organization import Organization

PREFIX = ["wsl.exe", "--distribution", "test-linux"]
EXEC = ["--exec", "/opt/kiro-cli", "acp", "--agent-engine", "v3", "--auth-method", "cli"]
REMOTE = "/drives/c/案件 A/workspaces/demo"


class WslCommandTest(TestCase):
    def test_parallel_start_and_fresh_resume(self):
        cwd = PureWindowsPath(r"C:\案件 A\workspaces\demo")
        joined = Barrier(3, timeout=5)

        class Shared(Future):
            def result(self):
                joined.wait()
                return super().result(timeout=5)

        def first(*args):
            joined.wait()
            return REMOTE

        with (
            patch("agokit.wsl.Future", Shared),
            patch("agokit.wsl._query", side_effect=first) as query,
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            commands = [
                PREFIX + EXEC,
                ["wsl.exe", "-d", "Test-Linux", "-e", "/bin/other"],
                PREFIX + EXEC,
            ]
            calls = [pool.submit(wsl.launch, cmd, cwd) for cmd in commands]
            for cmd, call in zip(commands, calls, strict=True):
                self.assertEqual(call.result(), ([*cmd[:3], "--cd", REMOTE, *cmd[3:]], REMOTE))
            query.assert_called_once()
            query.side_effect = None
            query.return_value = "/new/mount"
            self.assertEqual(wsl.launch(PREFIX + EXEC, cwd)[1], "/new/mount")
            self.assertEqual(query.call_count, 2)

    def test_timeout_does_not_retry_or_poison_next_run(self):
        cwd = PureWindowsPath(r"C:\demo")
        with patch("agokit.wsl.subprocess.run") as run:
            run.side_effect = subprocess.TimeoutExpired("wsl.exe", 15)
            with self.assertRaisesRegex(wsl.WslError, "15 秒でタイムアウト"):
                wsl.launch(PREFIX + EXEC, cwd)
            run.assert_called_once()
            run.side_effect = None
            run.return_value.stdout = b"/mnt/c/demo"
            self.assertEqual(wsl.launch(PREFIX + EXEC, cwd)[1], "/mnt/c/demo")

    def test_distributions_start_independently(self):
        both = Barrier(2, timeout=5)

        def translate(argv, *args):
            both.wait()
            return "/" + argv[2]

        with patch("agokit.wsl._query", translate), ThreadPoolExecutor(max_workers=2) as pool:
            calls = [
                pool.submit(wsl.launch, ["wsl.exe", "-d", name, *EXEC], PureWindowsPath(r"C:\demo"))
                for name in ("a", "b")
            ]
            self.assertEqual([call.result()[1] for call in calls], ["/a", "/b"])

    def test_workspace_is_one_argument_on_both_sides(self):
        cwd = PureWindowsPath(r"C:\案件 A\workspaces\demo")
        with patch("agokit.wsl.subprocess.run") as run:
            run.return_value.stdout = (REMOTE + "\r\n").encode()
            argv, remote = wsl.launch(PREFIX + EXEC, cwd)
        self.assertEqual(
            run.call_args.args[0], [*PREFIX, "--exec", "/usr/bin/wslpath", "-a", "-u", str(cwd)]
        )
        self.assertEqual(argv, [*PREFIX, "--cd", REMOTE, *EXEC])
        self.assertEqual(remote, REMOTE)

    def test_distribution_and_command_validation(self):
        self.assertIsNone(wsl.distribution(["kiro-cli", "acp"]))
        argv = [r"C:\Windows\System32\WSL.EXE", "-d", "linux", "-e", "/bin/agent"]
        self.assertEqual(wsl.distribution(argv), "linux")
        for invalid in [PREFIX, PREFIX + ["--exec", "kiro-cli"], ["wsl.exe", "sh", "-c", "cmd"]]:
            with self.assertRaises(wsl.WslError):
                wsl.distribution(invalid)


class WslDeploymentTest(OrganizationCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch("agokit.deployment.shutil.which", return_value=str(self.root / "wsl.exe"))
        )
        self.run_cli("agent", "add", "checker", "--instructions", "確認担当")
        self.run_cli("runtime", "add", "kiro", "--command", *PREFIX, *EXEC)
        self.run_cli("deployment", "add", "worker", "--agent", "checker", "--runtime", "kiro")
        self.run_cli("project", "create", "demo")

    def test_delivered_roles_start_wsl_before_transfer(self):
        client = SimpleNamespace(org=Organization.load(self.root), usage={})
        receipt = {"path": "/assets/role", "binary": "verified"}
        for native, cwd in [(None, REMOTE), ("kiro", REMOTE + "/.agokit-roles/role")]:
            target = SimpleNamespace(
                command=PREFIX + EXEC, native=native, remote=None, delivery=True
            )

            def transfer(org, deployment, workspace):
                query.assert_called_once()
                self.assertEqual(
                    str(workspace) if workspace else None, REMOTE if deployment.native else None
                )
                return receipt["path"]

            with (
                self.subTest(native=native),
                patch("agokit.delivery.ensure", return_value=receipt),
                patch("agokit.delivery.transfer", transfer),
                patch("agokit.probes.executable_hash", return_value="verified"),
                patch("agokit.wsl._query", return_value=REMOTE) as query,
                patch("agokit.dispatch.spawn_agent_process", side_effect=InterruptedError) as spawn,
            ):
                with self.assertRaises(InterruptedError):
                    asyncio.run(dispatch.turn(client, target, client.org.workspace("demo"), "test"))
                query.assert_called_once()
                self.assertEqual(list(spawn.call_args.args[1:]), [*PREFIX, "--cd", cwd, *EXEC])
                self.assertEqual(client.usage["connection_failure"], "spawn:InterruptedError")

    def test_preflight_and_handshake_serial_prompts_parallel(self):
        path = self.root / "deployments/worker.yaml"
        path.write_text(path.read_text() + "delivery: true\n")
        org = Organization.load(self.root)
        calls = []

        @asynccontextmanager
        async def spawn(client, *args, **kwargs):
            conn = AsyncMock()
            conn.initialize.return_value = SimpleNamespace(protocol_version=PROTOCOL_VERSION)
            conn.new_session.return_value = SimpleNamespace(
                session_id=str(client.session),
                modes=SimpleNamespace(current_mode_id="agokit-checker"),
            )
            yield conn, None

        async def select(conn, info, session, client, target):
            await asyncio.sleep(0.08)
            calls.append("connected")
            client.usage["model"] = {}

        async def run():
            barrier = asyncio.Barrier(3)

            async def prompt(*args):
                calls.append("prompt")
                await barrier.wait()
                return SimpleNamespace(stop_reason="end_turn")

            with patch("agokit.dispatch.bounded_prompt", prompt):
                async with asyncio.timeout(8):
                    return await asyncio.gather(
                        *(dispatch.ask(org, "worker", "demo", str(i)) for i in range(3))
                    )

        def step(name, value):
            def call(*args, **kwargs):
                calls.append(name)
                return value

            return call

        with (
            patch("agokit.delivery.ensure", return_value={"path": "/assets/x", "binary": "ok"}),
            patch("agokit.wsl._query", step("path", REMOTE)),
            patch("agokit.delivery.transfer", step("transfer", "/assets/x")),
            patch("agokit.probes.executable_hash", step("hash", "ok")),
            patch("agokit.dispatch.spawn_agent_process", spawn),
            patch("agokit.models.select", select),
        ):
            self.assertEqual([r["stop_reason"] for r in asyncio.run(run())], ["end_turn"] * 3)
        self.assertEqual(calls, ["path", "transfer", "hash", "connected", "prompt"] * 3)

    def test_cancelled_waiter_and_failed_owner_release_connection(self):
        org = Organization.load(self.root)
        target = SimpleNamespace(remote=None, command=PREFIX + EXEC)

        async def run():
            with self.assertRaises(InterruptedError):
                async with wsl.connecting(org, target):
                    async with wsl.connecting(org, SimpleNamespace(remote=True)):
                        pass
                    with self.assertRaises(TimeoutError):
                        async with asyncio.timeout(0.1), wsl.connecting(org, target):
                            self.fail("second connection entered")
                    raise InterruptedError
            async with asyncio.timeout(1), wsl.connecting(org, target):
                pass

        asyncio.run(run())

    def test_preflight_failure_in_history_without_command_or_stderr(self):
        path = self.root / "deployments/worker.yaml"
        path.write_text(path.read_text() + "delivery: true\n")
        receipt = {"path": "/assets/x", "generation": 1, "at": "0", "binary": "ok"}
        with (
            patch("agokit.delivery.ensure", return_value=receipt),
            patch("agokit.wsl._query", return_value=REMOTE),
            patch("agokit.delivery.transfer", return_value="/assets/x"),
            patch("agokit.probes.executable_hash") as check,
            patch("agokit.dispatch.spawn_agent_process") as spawn,
        ):
            error = wsl.WslError("hash")
            error.__cause__ = subprocess.TimeoutExpired("private", 15, stderr=b"private")
            check.side_effect = error
            with self.assertRaises(harness.HarnessError):
                asyncio.run(dispatch.ask(Organization.load(self.root), "worker", "demo", "test"))
            spawn.assert_not_called()
        (entry,) = self.run_cli("session", "history", "--project", "demo")
        self.assertEqual(entry["kind"], "not_sent")
        self.assertEqual(entry["usage"]["connection_failure"], "executable_hash:TimeoutExpired:15s")
        self.assertNotIn("private", str(entry))

    @patch("agokit.wsl.subprocess.run")
    def test_probe_and_session_use_resolved_command(self, run):
        run.return_value.stdout = b""
        shown = self.run_cli("deployment", "show", "worker")
        checked = self.run_cli("deployment", "check", "worker")
        self.assertEqual(checked["revision"], shown["revision"])
        self.assertEqual(checked["wsl"], "test-linux")
        run.assert_not_called()
        self.run_cli("deployment", "check", "worker", "--probe")
        self.assertEqual(run.call_args.args[0][3:5], ["--exec", "/usr/bin/test"])
        self.assertNotIn("acp", run.call_args.args[0])
        run.side_effect = subprocess.CalledProcessError(1, "test")
        failed = self.run_cli("deployment", "check", "worker", "--probe", exit_code=1)
        self.assertFalse(failed["ok"])
        self.assertIn("test-linux", failed["error"])

    @patch("agokit.dispatch.spawn_agent_process")
    @patch("agokit.wsl._query", return_value=REMOTE)
    def test_new_load_and_resume_share_the_same_workspace(self, query, spawn):
        conn = AsyncMock()
        caps = SimpleNamespace(session_capabilities=None, load_session=True)
        conn.initialize.return_value = SimpleNamespace(
            protocol_version=PROTOCOL_VERSION, agent_capabilities=caps
        )
        conn.new_session.return_value = SimpleNamespace(session_id="external")
        conn.prompt.return_value = SimpleNamespace(usage=None, stop_reason="end_turn")
        spawn.return_value.__aenter__.return_value = conn, None
        first = self.run_cli("ask", "worker", "確認", "--project", "demo")
        second = self.run_cli("session", "resume", str(first["session"]), "続き")
        caps.session_capabilities = SimpleNamespace(resume={})
        self.run_cli("session", "resume", str(second["session"]), "さらに続き")
        cwd = self.root / "workspaces" / "demo"
        self.assertEqual(query.call_count, 3)
        for call in spawn.call_args_list:
            self.assertEqual(call.kwargs["cwd"], cwd)
            self.assertEqual(list(call.args[2:]), [*PREFIX[1:], "--cd", REMOTE, *EXEC])
        conn.new_session.assert_awaited_once_with(cwd=REMOTE, mcp_servers=[])
        for restore in (conn.load_session, conn.resume_session):
            restore.assert_awaited_once_with(cwd=REMOTE, session_id="external", mcp_servers=[])
        revision = self.run_cli("deployment", "check", "worker")["revision"]
        self.assertEqual({s["revision"] for s in self.run_cli("session", "list")}, {revision})

    @patch("agokit.dispatch.spawn_agent_process")
    @patch("agokit.wsl._query", return_value="/wrong\n/ambiguous")
    def test_invalid_translation_closes_session_without_launching(self, query, spawn):
        error = self.run_cli("ask", "worker", "確認", "--project", "demo", error=True)
        self.assertIn("WSL", error)
        spawn.assert_not_called()
        status = self.run_cli("status")
        self.assertEqual(status["open_sessions"], 0)
        self.assertEqual(status["jobs"], {"failed": 1})
