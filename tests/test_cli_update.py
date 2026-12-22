"""The AI CLI update job: which command it runs, when, and what it says about it.

The CLIs are small fake programs on a PATH of their own; the scheduler, the
network probe and the notifier are replaced at their boundaries.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ai_accounts import _utils as u
from ai_accounts import autoswitch as aw
from ai_accounts import autoswitch_timer as at
from ai_accounts import cli_update as cu
from ai_accounts import config_menu, i18n, migrations
from ai_accounts.providers import PROVIDERS

MIN, HOUR, DAY = 60, 3600, 86400
REAL_SYNC = cu.sync  # conftest stubs it for every test
T0 = 1_800_000_000.0
posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake CLIs are shell scripts")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A PATH with only the fake CLIs a test installs, and a network that works."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]))
    monkeypatch.setattr(cu, "_online", lambda: True)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(aw, "notify", lambda title, message, image=None: sent.append((title, message)) or True)
    aw.save_config({"language": "en"})

    class World:
        bin = bin_dir
        messages = sent

        @staticmethod
        def cli(name, version="1.0.0", new="1.1.0", code=0, at=None):
            """Install a fake CLI whose update command moves it to *new* and exits *code*."""
            home = (at or tmp_path / "apps" / name)
            home.mkdir(parents=True, exist_ok=True)
            (home / "version").write_text(version, encoding="utf-8")
            script = home / name
            script.write_text(
                "#!/bin/sh\n"
                f'if [ "$1" = --version ]; then echo "{name} $(cat "{home}/version") (build 7)"; exit 0; fi\n'
                f'echo "$0 $*" >> "{tmp_path}/calls"\n'
                f'printf %s "{new}" > "{home}/version"\n'
                f"exit {code}\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            link = bin_dir / name
            if not link.exists():
                link.symlink_to(script)
            return script

        @staticmethod
        def calls():
            path = tmp_path / "calls"
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            return [f"{os.path.basename(line.split()[0])} {' '.join(line.split()[1:])}" for line in lines]

    return World


def short(path):
    return str(path).replace(str(Path.home()), "~", 1)


def log_text():
    return cu.log_path().read_text(encoding="utf-8")


# ── which command updates a CLI ──────────────────────────────────────────────


def provider(key):
    return next(p for p in PROVIDERS if p.key == key)


@posix_only
@pytest.mark.parametrize(
    ("key", "installed_at", "command"),
    [
        ("codex", "Caskroom/codex/0.9.0", ["brew", "upgrade", "--cask", "codex"]),
        ("copilot", "Caskroom/copilot-cli/1.0.0", ["brew", "upgrade", "--cask", "copilot-cli"]),
        ("opencode", "Cellar/opencode/2.0.0/bin", ["brew", "upgrade", "opencode"]),
        ("vibe", "uv/tools/mistral-vibe/bin", ["uv", "tool", "upgrade", "mistral-vibe"]),
        ("vibe", "pipx/venvs/mistral-vibe/bin", ["pipx", "upgrade", "mistral-vibe"]),
    ],
)
def test_a_cli_from_a_package_manager_is_updated_by_that_manager(world, tmp_path, key, installed_at, command):
    world.cli(key, at=tmp_path / installed_at)
    assert cu.update_command(provider(key), str(world.bin / key)) == command


@pytest.mark.parametrize(
    ("key", "arguments"),
    [("codex", ["update"]), ("claude", ["update"]), ("agy", ["update"]), ("grok", ["update"]),
     ("copilot", ["update"]), ("devin", ["update"]), ("opencode", ["upgrade"])],
)
def test_any_other_install_updates_itself(key, arguments):
    assert cu.update_command(provider(key), f"/opt/{key}") == [f"/opt/{key}", *arguments]


def test_a_cli_that_would_ask_questions_is_left_to_the_user():
    assert cu.update_command(provider("vibe"), "/opt/vibe") is None


def wrap(world, tmp_path, name, runs):
    """Put a shell script called *name* first on PATH which hands everything to *runs*."""
    front = tmp_path / "front"
    front.mkdir()
    script = front / name
    script.write_text(f'#!/usr/bin/env bash\nexec "{runs}" "$@"\n', encoding="utf-8")
    script.chmod(0o755)
    os.environ["PATH"] = os.pathsep.join([str(front), os.environ["PATH"]])  # restored by the world fixture
    return script


@posix_only
def test_a_wrapper_script_is_updated_by_the_manager_of_the_cli_it_starts(world, tmp_path):
    keg = tmp_path / "Cellar/opencode-v2/2.0.22/bin"
    world.cli("opencode", version="2.0.22", at=keg)
    wrap(world, tmp_path, "opencode", world.bin / "opencode")
    brew = world.bin / "brew"
    brew.write_text(f'#!/bin/sh\necho "$0 $*" >> "{tmp_path}/calls"\nprintf 2.6.6 > "{keg}/version"\n', encoding="utf-8")
    brew.chmod(0o755)
    cu.run_once(T0)
    assert world.calls() == ["brew upgrade opencode-v2"]
    assert world.messages == [("⬆️ Updated", "✅ OpenCode 2.0.22 → 2.6.6 (brew)")]


@posix_only
def test_a_script_that_starts_another_copy_is_not_mistaken_for_a_wrapper(world, tmp_path):
    """A pnpm or asdf shim is a shell script too, but the brew copy behind it on PATH is not what it runs."""
    world.cli("codex", version="1.0.0", at=tmp_path / "Cellar/codex/1.0.0/bin")
    other = world.cli("codex", version="3.0.0", at=tmp_path / "pnpm/codex")
    shim = str(wrap(world, tmp_path, "codex", other))
    assert cu.update_command(provider("codex"), shim) == [shim, "update"]
    assert cu.installed_by(shim) == ""


# ── one run ──────────────────────────────────────────────────────────────────


@posix_only
def test_every_installed_cli_is_updated_and_announced_in_one_message(world):
    world.cli("codex")
    world.cli("claude", version="2.0.0", new="2.0.0")  # already the newest
    world.cli("opencode", version="3.0.0", new="3.1.0")
    cu.run_once(T0)
    assert world.calls() == ["codex update", "claude update", "opencode upgrade"]
    assert world.messages == [("⬆️ Updated", "✅ Codex 1.0.0 → 1.1.0\n✅ OpenCode 3.0.0 → 3.1.0")]
    assert "claude: 2.0.0 is up to date" in log_text()


@posix_only
def test_nothing_new_is_logged_but_never_announced(world):
    world.cli("codex", new="1.0.0")
    cu.run_once(T0)
    assert world.messages == []
    assert "codex: 1.0.0 is up to date" in log_text()


@posix_only
@pytest.mark.parametrize(
    ("lang", "expected"),
    [
        ("zh-TW", ("⬆️ 已更新", "✅ Claude Code 2.1.352 → 2.1.360（brew）")),
        ("en", ("⬆️ Updated", "✅ Claude Code 2.1.352 → 2.1.360 (brew)")),
    ],
)
def test_the_message_names_the_product_and_what_updated_it(world, tmp_path, monkeypatch, lang, expected):
    aw.save_config({"language": lang})
    i18n.refresh()
    world.cli("claude", version="2.1.352", at=tmp_path / "Caskroom/claude-code/2.1.352")
    brew = world.bin / "brew"
    brew.write_text(
        f'#!/bin/sh\nprintf 2.1.360 > "{tmp_path}/Caskroom/claude-code/2.1.352/version"\n', encoding="utf-8"
    )
    brew.chmod(0o755)
    cu.run_once(T0)
    assert world.messages == [expected]


@posix_only
@pytest.mark.parametrize(
    ("installed_at", "manager"),
    [
        ("Caskroom/codex/0.9.0", "brew"),
        ("Cellar/codex/0.9.0/libexec/lib/node_modules/@openai/codex/bin", "brew"),
        ("uv/tools/codex/bin", "uv"),
        ("pipx/venvs/codex/bin", "pipx"),
        (".nvm/versions/node/v22.0.0/lib/node_modules/@openai/codex/bin", "npm"),
        (".bun/install/global/node_modules/@openai/codex/bin", "bun"),
        (".config/yarn/global/node_modules/@openai/codex/bin", ""),  # not one we can tell: say nothing
        (".local/share/codex", ""),
    ],
)
def test_the_manager_is_read_from_where_the_cli_is_installed(world, tmp_path, installed_at, manager):
    world.cli("codex", at=tmp_path / installed_at)
    assert cu.installed_by(str(world.bin / "codex")) == manager


def test_an_npm_shim_on_windows_is_recognised():
    assert cu.installed_by("/Users/someone/AppData/Roaming/npm/codex.CMD") == "npm"


@posix_only
def test_a_cli_that_updates_itself_still_names_its_manager(world, tmp_path):
    world.cli("codex", at=tmp_path / "lib/node_modules/@openai/codex/bin")
    cu.run_once(T0)
    assert world.calls() == ["codex update"]
    assert world.messages == [("⬆️ Updated", "✅ Codex 1.0.0 → 1.1.0 (npm)")]


def test_every_provider_has_a_product_name():
    assert all(p.name for p in PROVIDERS)


@posix_only
def test_clis_that_are_not_installed_are_skipped_without_a_word(world):
    cu.run_once(T0)  # not one of them is there
    assert (world.calls(), world.messages) == ([], [])
    (world.bin / "claude").symlink_to(world.bin / "gone")  # what an uninstall left behind
    world.cli("codex")
    cu.run_once(T0 + DAY)
    assert world.calls() == ["codex update"]
    assert world.messages == [("⬆️ Updated", "✅ Codex 1.0.0 → 1.1.0")]
    assert list(json.loads(cu.state_path().read_text(encoding="utf-8"))["clis"]) == ["codex"]


@posix_only
def test_a_leftover_launcher_that_cannot_start_is_skipped(world):
    """A version manager's shim stays on PATH after the CLI behind it is gone."""
    shim = world.bin / "claude"
    shim.write_text("#!/bin/sh\necho 'no version is set' >&2\nexit 126\n", encoding="utf-8")
    shim.chmod(0o755)
    world.cli("codex")
    cu.run_once(T0)
    assert world.messages == [("⬆️ Updated", "✅ Codex 1.0.0 → 1.1.0")]
    assert "claude: does not start" in log_text()


@posix_only
def test_a_cli_uninstalled_while_waiting_for_the_lock_is_skipped(world, monkeypatch):
    world.cli("codex")
    world.cli("claude")

    @contextlib.contextmanager
    def slow_lock(*_, **__):
        (world.bin / "codex").unlink()
        yield True

    monkeypatch.setattr(u, "file_lock", slow_lock)
    cu.run_once(T0)
    assert world.calls() == ["claude update"]
    assert world.messages == [("⬆️ Updated", "✅ Claude Code 1.0.0 → 1.1.0")]


@posix_only
def test_one_cli_that_crashes_the_updater_does_not_stop_the_others(world, monkeypatch):
    world.cli("codex")
    world.cli("claude")
    real = cu._update_one
    monkeypatch.setattr(cu, "_update_one", lambda p, *a: 1 / 0 if p.key == "codex" else real(p, *a))
    cu.run_once(T0)
    assert world.calls() == ["claude update"]
    (title, body), = world.messages
    assert title == "⚠️ Updated, some failed"
    assert "✅ Claude Code 1.0.0 → 1.1.0" in body and "❌ Codex" in body
    assert "ZeroDivisionError" in log_text()


@posix_only
def test_a_cli_switched_off_is_not_touched(world):
    world.cli("codex")
    world.cli("claude")
    aw.save_config({"cli_update_codex": False})
    cu.run_once(T0)
    assert world.calls() == ["claude update"]


@posix_only
def test_the_main_switch_stops_all_of_them(world):
    world.cli("codex")
    aw.save_config({"cli_update": False})
    cu.run_once(T0)
    assert world.calls() == [] and not cu.state_path().exists()


@posix_only
def test_a_failure_is_announced_once_until_it_works_again(world):
    world.cli("codex", new="1.0.0", code=1)
    world.cli("claude")
    cu.run_once(T0)
    [(title, body)] = world.messages
    assert title == "⚠️ Updated, some failed"
    assert body == (
        "✅ Claude Code 1.0.0 → 1.1.0\n\n"
        "❌ Codex still 1.0.0\n💡 Update by hand: codex update\n\n"
        f"📄 Log: {short(cu.log_path())}"
    )
    cu.run_once(T0 + DAY)
    assert len(world.messages) == 1  # still failing: no second message
    world.cli("codex", new="1.2.0")
    cu.run_once(T0 + 2 * DAY)
    assert "✅ Codex 1.0.0 → 1.2.0" in world.messages[-1][1]
    world.cli("codex", version="1.2.0", new="1.2.0", code=1)
    cu.run_once(T0 + 3 * DAY)
    assert world.messages[-1][0] == "❌ Update failed" and "❌ Codex still 1.2.0" in world.messages[-1][1]


@posix_only
def test_a_new_version_counts_as_updated_even_if_the_updater_complained(world):
    world.cli("codex", code=1)
    cu.run_once(T0)
    assert "✅ Codex 1.0.0 → 1.1.0" in world.messages[0][1]


@posix_only
def test_a_cli_that_no_longer_starts_after_its_update_is_a_failure(world):
    script = world.cli("codex")
    script.write_text(script.read_text(encoding="utf-8").replace("exit 0; fi", "exit 0; fi; rm \"$0\""), encoding="utf-8")
    cu.run_once(T0)
    assert "codex" in world.messages[0][1] and "❌" in world.messages[0][1]


@posix_only
def test_one_cli_that_cannot_be_started_does_not_stop_the_others(world):
    world.cli("codex").write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    world.cli("claude")
    cu.run_once(T0)
    assert world.calls() == ["claude update"]
    assert "✅ Claude Code 1.0.0 → 1.1.0" in world.messages[0][1]


@posix_only
def test_an_update_that_never_ends_is_left_running_and_reported(world, monkeypatch):
    script = world.cli("codex")
    script.write_text(script.read_text(encoding="utf-8").replace('echo "$0', 'sleep 2; echo "$0'), encoding="utf-8")
    monkeypatch.setattr(cu, "_UPDATE_LIMIT_SEC", 0.1)
    cu.run_once(T0)
    assert "codex" in world.messages[0][1]
    assert "still running" in log_text()


@posix_only
def test_updaters_get_no_input_and_homebrew_asks_nothing(world):
    script = world.cli("codex")
    script.write_text(
        script.read_text(encoding="utf-8").replace('echo "$0', 'read answer; echo "ask=$HOMEBREW_NO_ASK got=$answer"; echo "$0'),
        encoding="utf-8",
    )
    cu.run_once(T0)
    assert "ask=1 got=\n" in log_text()


@posix_only
@pytest.mark.parametrize(
    ("printed", "version"),
    [("1.0.122.", "1.0.122"), ("0.9.0-beta.1,", "0.9.0-beta.1"), ("2026.12.1+abc", "2026.12.1+abc"), ("none", "")],
)
def test_the_version_is_read_without_the_punctuation_around_it(world, printed, version):
    assert cu._version(str(world.cli("copilot", version=printed))) == version


# ── when it runs ─────────────────────────────────────────────────────────────


@posix_only
def test_missed_runs_become_one_run_at_boot(world):
    world.cli("codex", new="1.0.0")
    cu.run_once(T0)
    boot = T0 + 5 * DAY
    for second in (0, 5, 60, 15 * MIN):
        cu.run_once(boot + second)
    assert len(world.calls()) == 2


@posix_only
def test_no_network_is_not_counted_as_a_run(world, monkeypatch):
    world.cli("codex")
    monkeypatch.setattr(cu, "_online", lambda: False)
    cu.run_once(T0)
    assert world.calls() == [] and world.messages == []
    monkeypatch.setattr(cu, "_online", lambda: True)
    cu.run_once(T0 + 15 * MIN)
    assert world.calls() == ["codex update"]


@posix_only
def test_a_run_cut_short_is_not_repeated_until_the_next_interval(world, monkeypatch):
    world.cli("codex")

    def power_cut(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(u, "run_logged", power_cut)
        cu.run_once(T0)
    cu.run_once(T0 + 15 * MIN)
    assert world.calls() == []
    cu.run_once(T0 + DAY)
    assert world.calls() == ["codex update"]


@posix_only
def test_it_waits_while_ai_accounts_itself_is_busy(world, monkeypatch):
    world.cli("codex")
    monkeypatch.setattr(cu, "_LOCK_WAIT_SEC", 0)
    with u.file_lock(aw.update_lock_path(), timeout=0):
        cu.run_once(T0)
    assert world.calls() == []
    cu.run_once(T0 + 15 * MIN)
    assert world.calls() == ["codex update"]


@posix_only
def test_a_run_that_waited_for_another_one_does_not_repeat_its_work(world, monkeypatch):
    # cron starts a run every minute at a 1-minute interval, however long the last one takes.
    world.cli("codex")

    @contextlib.contextmanager
    def lock_after_another_run(path, timeout):
        cu.state_path().write_text(json.dumps({"checked_at": T0 + 30}), encoding="utf-8")
        yield True

    monkeypatch.setattr(u, "file_lock", lock_after_another_run)
    cu.run_once(T0)
    assert world.calls() == []


@pytest.mark.parametrize(("interval", "tick"), [("1m", MIN), ("1h", 15 * MIN), ("1d", 15 * MIN)])
def test_the_job_wakes_often_enough_to_retry_soon_after_an_offline_boot(interval, tick):
    aw.save_config({"cli_update_interval": interval})
    assert cu.tick_sec() == tick


# ── the note beside each CLI in the settings page ────────────────────────────


@posix_only
def test_the_note_says_what_the_user_cannot_see_from_the_switch(world):
    assert cu.note("codex", "en") == "not installed"
    assert cu.note("codex", "zh-TW") == "未安裝"
    world.cli("codex")
    assert cu.note("codex", "en") == ""  # installed, never updated by this job
    cu.run_once(T0)
    assert cu.note("codex", "en") == "1.1.0"
    world.cli("codex", version="1.1.0", new="1.1.0", code=1)
    cu.run_once(T0 + DAY)
    assert cu.note("codex", "en") == "last update failed"
    world.cli("vibe")
    assert cu.note("vibe", "en") == "update it by hand"


# ── its OS job ───────────────────────────────────────────────────────────────


@pytest.fixture
def jobs(monkeypatch):
    calls: list[object] = []
    present: set[str] = set()

    def install(interval_sec=None, job=at.AUTOSWITCH):
        present.add(job.label)
        calls.append((job.label, interval_sec))

    def uninstall(job=at.AUTOSWITCH):
        present.discard(job.label)
        calls.append((job.label, "removed"))

    monkeypatch.setattr(cu, "sync", REAL_SYNC)
    monkeypatch.setattr(at, "install", install)
    monkeypatch.setattr(at, "uninstall", uninstall)
    monkeypatch.setattr(at, "status", lambda job=at.AUTOSWITCH: "installed" if job.label in present else "not installed")
    monkeypatch.setattr(cu.time, "time", lambda: T0)
    return calls


def test_the_switch_adds_and_removes_the_job(jobs):
    config_menu._save_config({"cli_update": True})
    config_menu._save_config({"cli_update": False})
    config_menu._save_config({"cli_update_interval": "6h"})
    assert jobs == [(cu.JOB.label, 15 * MIN), (cu.JOB.label, "removed")]


def test_a_single_cli_switch_does_not_touch_the_scheduler(jobs):
    config_menu._save_config({"cli_update": True})
    del jobs[:]
    config_menu._save_config({"cli_update_codex": False})
    assert jobs == []


@posix_only
def test_scheduling_it_updates_nothing_until_one_interval_later(jobs, world):
    world.cli("codex")
    config_menu._save_config({"cli_update": True, "cli_update_interval": "6h"})
    cu.run_once(T0 + 1)  # the scheduler starts the job as soon as it is registered
    assert world.calls() == []
    config_menu._save_config({"cli_update_interval": "12h"})  # already scheduled: the clock keeps running
    cu.run_once(T0 + 12 * HOUR)
    assert world.calls() == ["codex update"]


@posix_only
def test_the_job_finds_clis_that_only_the_users_shell_has_on_its_path(jobs, world, tmp_path, monkeypatch):
    monkeypatch.delenv(migrations.BACKGROUND_ENV, raising=False)
    config_menu._save_config({"cli_update": True})
    shell_path = os.environ["PATH"]
    world.cli("codex")
    other = tmp_path / "other"  # another copy, which is not the one the user runs
    other.mkdir()
    (other / "codex").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (other / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{other}:/usr/bin:/bin")
    monkeypatch.setattr(cu.time, "time", lambda: T0 + 2 * DAY)
    monkeypatch.setattr(u, "extend_background_path", lambda: None)
    assert cu.main(["run"]) == 0
    assert world.calls() == ["codex update"]
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv(migrations.BACKGROUND_ENV, "1")
    cu.sync()  # a repair in the background has no user PATH to offer
    assert json.loads(cu.state_path().read_text(encoding="utf-8"))["path"] == shell_path


def test_the_job_drops_saved_path_entries_that_others_could_fill(tmp_path, monkeypatch):
    kept, project, venv, shared = (
        tmp_path / name for name in ("kept", "app/node_modules/.bin", "env/bin", "shared")
    )
    for folder in (kept, project, venv, shared):
        folder.mkdir(parents=True)
    (venv.parent / "pyvenv.cfg").write_text("", encoding="utf-8")
    shared.chmod(0o777)
    saved = [str(project), str(venv), str(shared), "bin", "", str(tmp_path / "gone"), str(kept)]
    u.atomic_write_json(cu.state_path(), {"path": os.pathsep.join(saved)})
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(cu, "run_once", lambda: 0)
    assert cu._run() == 0
    expected = [str(kept), "/usr/bin"] if os.name != "nt" else [str(shared), str(kept), "/usr/bin"]
    assert os.environ["PATH"] == os.pathsep.join(expected)


def test_a_crash_is_logged_and_other_arguments_are_refused(monkeypatch, capsys):
    monkeypatch.setenv(migrations.BACKGROUND_ENV, "")
    monkeypatch.setenv("PATH", os.environ["PATH"])

    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(cu, "run_once", broken)
    assert cu.main(["run"]) == 1
    assert "RuntimeError: boom" in log_text()
    assert cu.main([]) == 2
    assert "usage" in capsys.readouterr().err


def test_the_scheduled_command_line_really_starts(tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"cli_update": false}', encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-m", cu.JOB.module, "run"], capture_output=True, text=True, timeout=60,
        env={**os.environ, "AI_ACCOUNTS_CONFIG_JSON": str(config)},
    )
    assert (done.returncode, done.stderr) == (0, "")
