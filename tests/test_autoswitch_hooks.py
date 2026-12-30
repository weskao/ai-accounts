"""Event-triggered autoswitch hook configuration and dispatch."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from ai_accounts import _utils as u
from ai_accounts import autoswitch_hooks as hooks


class HookConfigTests(unittest.TestCase):
    def test_windows_command_quotes_interpreter_for_windows_shell(self) -> None:
        executable = r"C:\Program Files\Python\python.exe"
        with mock.patch.object(u, "IS_WINDOWS", True), mock.patch.object(sys, "executable", executable):
            self.assertEqual(
                hooks.command("codex"),
                f'"{executable}" -m ai_accounts.autoswitch_hooks run codex',
            )

    @unittest.skipIf(os.name == "nt", "POSIX shell expansion")
    def test_claude_command_writes_a_home_interpreter_as_home_var(self) -> None:
        home = "/home/demo"
        exe = f"{home}/.local/share/uv/tools/ai-accounts/bin/python"
        with mock.patch.object(u, "IS_WINDOWS", False), mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(sys, "executable", exe):
            claude = hooks.command("claude")
            codex = hooks.command("codex")
        self.assertEqual(
            claude,
            '"$HOME/.local/share/uv/tools/ai-accounts/bin/python" -m ai_accounts.autoswitch_hooks run claude',
        )
        self.assertEqual(codex, f"{exe} -m ai_accounts.autoswitch_hooks run codex")
        out = subprocess.run(  # the shell must resolve it back to the real interpreter
            ["sh", "-c", f"printf %s {claude.split(' -m ')[0]}"],
            env={"HOME": home}, capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(out, exe)
        with mock.patch.object(u, "IS_WINDOWS", False), mock.patch.dict(os.environ, {"HOME": home}), \
                mock.patch.object(sys, "executable", "/home/demox/bin/python"):
            self.assertFalse(hooks.command("claude").startswith('"$HOME'))  # prefix, not a subdir

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CODEX_HOME": str(self.home / ".codex"),
                "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
                "GEMINI_HOME": str(self.home / ".gemini"),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        # `agy` is only a provider where the OS credential store is reachable;
        # pin it so these cases assert the same hook set on every runner.
        keyring = mock.patch.object(u, "go_keyring_available", return_value=(True, ""))
        keyring.start()
        self.addCleanup(keyring.stop)

    def read(self, relative: str) -> dict:
        return json.loads((self.home / relative).read_text(encoding="utf-8"))

    def test_install_merges_all_quota_provider_hooks_once(self) -> None:
        claude = self.home / ".claude" / "settings.json"
        claude.parent.mkdir(parents=True)
        claude.write_text(
            json.dumps({"model": "sonnet", "hooks": {"Stop": [{"hooks": [{"command": "keep"}]}]}}),
            encoding="utf-8",
        )
        agy = self.home / ".gemini" / "config" / "hooks.json"
        agy.parent.mkdir(parents=True)
        agy.write_text(json.dumps({"orca-status": {"Stop": []}}), encoding="utf-8")

        hooks.install()
        hooks.install()

        codex = self.read(".codex/hooks.json")
        self.assertEqual(len(codex["hooks"]["Stop"]), 1)
        self.assertEqual(
            codex["hooks"]["Stop"][0]["hooks"][0]["command"], hooks.command("codex")
        )
        claude_data = self.read(".claude/settings.json")
        self.assertEqual(claude_data["model"], "sonnet")
        self.assertEqual(claude_data["hooks"]["Stop"][0]["hooks"][0]["command"], "keep")
        self.assertEqual(len(claude_data["hooks"]["Stop"]), 2)
        self.assertEqual(
            claude_data["hooks"]["Stop"][1]["hooks"][0]["command"], hooks.command("claude")
        )
        agy_data = self.read(".gemini/config/hooks.json")
        self.assertIn("orca-status", agy_data)
        self.assertEqual(
            agy_data[hooks.MANAGED_HOOK]["Stop"][0]["command"], hooks.command("agy")
        )

    def test_codex_failure_hook_only_dispatches_failed_requests(self) -> None:
        hooks.install()
        hooks.install()
        events = self.read(".codex/hooks.json")["hooks"]
        self.assertIn("PostModelRequest", events)
        [group] = events["PostModelRequest"]
        [handler] = group["hooks"]
        args = handler["command"].split(" -m ai_accounts.autoswitch_hooks ")[1].split()
        for payload, expected in (
            ('{"status":"failed","error":"Your workspace is out of credits."}', 1),
            ('{"status":"completed"}', 0),
            ('{"status":"cancelled"}', 0),
            ("null", 0),
            ("bad json", 0),
        ):
            with self.subTest(payload=payload), mock.patch.object(sys, "stdin", io.StringIO(payload)), \
                    mock.patch.object(subprocess, "Popen") as spawn, redirect_stdout(io.StringIO()) as out:
                self.assertEqual(hooks.main(args), 0)
                self.assertEqual(out.getvalue(), "{}\n")
                self.assertEqual(spawn.call_count, expected)
                if expected:
                    self.assertEqual(spawn.call_args.args[0], [
                        sys.executable, "-m", "ai_accounts.codex_accounts", "autoswitch",
                    ])

    def test_claude_failure_hook_matches_quota_errors(self) -> None:
        hooks.install()
        hooks.install()
        events = self.read(".claude/settings.json")["hooks"]
        self.assertIn("StopFailure", events)
        [group] = events["StopFailure"]
        self.assertEqual(set(group["matcher"].split("|")), {"rate_limit", "billing_error"})
        self.assertEqual(group["hooks"][0]["command"], hooks.command("claude"))

    def test_stop_only_installation_needs_repair_and_user_hooks_survive(self) -> None:
        hooks.install()
        codex = self.home / ".codex" / "hooks.json"
        data = self.read(".codex/hooks.json")
        user = {"hooks": [{"type": "command", "command": "keep"}]}
        data["hooks"]["PostModelRequest"] = [user]
        codex.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(hooks.any_installed())
        self.assertFalse(hooks.is_installed())
        hooks.install()
        self.assertTrue(hooks.is_installed())
        hooks.uninstall()
        self.assertEqual(self.read(".codex/hooks.json")["hooks"]["PostModelRequest"], [user])
        self.assertFalse(self.read(".claude/settings.json")["hooks"].get("StopFailure"))
        self.assertFalse(hooks.any_installed())

    def test_uninstall_removes_only_ai_accounts_hooks(self) -> None:
        hooks.install()
        codex = self.home / ".codex" / "hooks.json"
        data = json.loads(codex.read_text(encoding="utf-8"))
        data["hooks"]["Stop"].append({"hooks": [{"command": "keep"}]})
        codex.write_text(json.dumps(data), encoding="utf-8")

        hooks.uninstall()

        self.assertEqual(self.read(".codex/hooks.json")["hooks"]["Stop"], [{"hooks": [{"command": "keep"}]}])
        self.assertNotIn(hooks.MANAGED_HOOK, self.read(".gemini/config/hooks.json"))

    def test_install_rewrites_hooks_left_by_another_interpreter(self) -> None:
        stale_codex = "/old/venv/bin/python3 -m ai_accounts.autoswitch_hooks run codex"
        stale_agy = "/old/venv/bin/python3 -m ai_accounts.autoswitch_hooks run agy"
        codex = self.home / ".codex" / "hooks.json"
        codex.parent.mkdir(parents=True)
        codex.write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [
                            {"hooks": [{"command": "keep"}, {"command": stale_codex}]},
                            {"hooks": [{"command": stale_codex}]},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        agy = self.home / ".gemini" / "config" / "hooks.json"
        agy.parent.mkdir(parents=True)
        agy.write_text(
            json.dumps({hooks.MANAGED_HOOK: {"Stop": [{"command": stale_agy}]}}),
            encoding="utf-8",
        )

        self.assertFalse(hooks.is_installed())
        hooks.install()

        self.assertTrue(hooks.is_installed())
        stop = self.read(".codex/hooks.json")["hooks"]["Stop"]
        self.assertEqual(
            [hook["command"] for group in stop for hook in group["hooks"]],
            ["keep", hooks.command("codex")],
        )
        agy_data = self.read(".gemini/config/hooks.json")
        self.assertEqual(agy_data[hooks.MANAGED_HOOK]["Stop"][0]["command"], hooks.command("agy"))

    def test_install_leaves_a_foreign_managed_key_alone(self) -> None:
        agy = self.home / ".gemini" / "config" / "hooks.json"
        agy.parent.mkdir(parents=True)
        foreign: dict = {hooks.MANAGED_HOOK: {"Stop": [{"command": "someone else"}]}}
        agy.write_text(json.dumps(foreign), encoding="utf-8")

        hooks.install()

        self.assertEqual(self.read(".gemini/config/hooks.json"), foreign)

    def test_is_installed_survives_a_differing_interpreter_symlink(self) -> None:
        """`uv tool install` symlinks both `python` and `python3` to the same
        interpreter; whichever one launched the current process becomes
        `sys.executable`, and it need not match the symlink recorded when the
        hook was installed. `is_installed()` must recognize its own hook by
        module ownership, not by re-deriving today's `command()` string and
        comparing it byte-for-byte — else a correctly installed hook reads as
        missing depending only on which symlink happens to be invoking.
        """
        with mock.patch.object(sys, "executable", "/tool/bin/python"):
            hooks.install()
            self.assertTrue(hooks.is_installed())

        with mock.patch.object(sys, "executable", "/tool/bin/python3"):
            self.assertTrue(hooks.is_installed())

    def test_an_unreachable_credential_store_skips_the_agy_hook(self) -> None:
        with mock.patch.object(u, "go_keyring_available", return_value=(False, "no secret-tool")):
            hooks.install()
            self.assertTrue(hooks.is_installed())

        self.assertTrue((self.home / ".codex" / "hooks.json").exists())
        self.assertTrue((self.home / ".claude" / "settings.json").exists())
        self.assertFalse((self.home / ".gemini" / "config" / "hooks.json").exists())


class HookRunnerTests(unittest.TestCase):
    def test_codex_hook_returns_before_its_autoswitch_worker_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            worker = Path(home) / "fake_codex_autoswitch.py"
            worker.write_text(
                "from pathlib import Path\n"
                "import time\n"
                "deadline = time.monotonic() + 3\n"
                "while not Path('hook-returned').exists() and time.monotonic() < deadline:\n"
                "    time.sleep(0.02)\n"
                "Path('result.tmp').write_text(str(Path('hook-returned').exists()), encoding='utf-8')\n"
                "Path('result.tmp').rename('result')\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, "-c",
                 "from ai_accounts import autoswitch_hooks as hooks; "
                 "hooks._MODULES['codex'] = 'fake_codex_autoswitch'; "
                 "raise SystemExit(hooks.main(['run', 'codex']))"],
                cwd=home, capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "{}\n")
            (Path(home) / "hook-returned").touch()
            receipt = Path(home) / "result"
            deadline = time.monotonic() + 5
            while not receipt.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(receipt.exists(), "auto-switch worker did not finish")
            self.assertEqual(receipt.read_text(encoding="utf-8"), "True")

    @unittest.skipIf(os.name == "nt", "POSIX hook PATH")
    def test_agy_hook_finds_the_cli_with_a_minimal_path(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            executable = Path(home) / ".local" / "bin" / "agy"
            executable.parent.mkdir(parents=True)
            executable.touch(mode=0o700)

            def run_provider(*_args, **_kwargs):
                self.assertEqual(shutil.which("agy"), str(executable))
                return subprocess.CompletedProcess([], 0)

            with (
                mock.patch.dict(os.environ, {"HOME": home, "PATH": "/usr/bin:/bin"}),
                mock.patch.object(hooks.subprocess, "run", side_effect=run_provider) as run,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(hooks.main(["run", "agy"]), 0)
            run.assert_called_once()

    def test_runner_reuses_the_provider_autoswitch_command_and_returns_hook_json(self) -> None:
        result = subprocess.CompletedProcess([], 0, stdout="switched", stderr="")
        out = io.StringIO()
        with mock.patch.object(hooks.subprocess, "run", return_value=result) as run, redirect_stdout(out):
            rc = hooks.main(["run", "claude"])

        self.assertEqual(rc, 0)
        run.assert_called_once_with(
            [sys.executable, "-m", "ai_accounts.claude_accounts", "autoswitch"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        self.assertEqual(out.getvalue(), "{}\n")
