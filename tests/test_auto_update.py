"""The auto-update job: when it checks, what it installs, and what it says about it.

The network, the installer, the scheduler and the notifier are replaced at their
boundaries; the config and state files are real files in a temp dir.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import update_kit

from ai_accounts import _utils as u
from ai_accounts import auto_update as au
from ai_accounts import autoswitch as aw
from ai_accounts import autoswitch_timer as at
from ai_accounts import config_schema, i18n, migrations, update_check

MIN, HOUR = 60, 3600
REAL_SYNC = au.sync  # conftest stubs it for every test
REAL_APPLY = getattr(au, "_apply_new_job", None)
T0 = 1_800_000_000.0


class World:
    """One machine: which release is out, which is installed, what got sent."""

    def __init__(self):
        self.latest: str | Exception = "v9.1.0"
        self.installed = "9.0.0"
        self.install_works = True
        self.exit_code: int | None = 0
        self.migrate_works = True
        self.migrations = 0
        self.checks = 0
        self.updates = 0
        self.sent: list[tuple[str, str]] = []
        self.applied: list[tuple[str, int]] = []  # the version that re-registered the job, messages sent by then

    def latest_tag(self, repo, **_):
        self.checks += 1
        if isinstance(self.latest, Exception):
            raise self.latest
        return self.latest

    def update(self):
        self.updates += 1
        if self.install_works:
            self.installed = self.latest.lstrip("v")
        return self.exit_code

    def migrate(self):
        self.migrations += 1
        return self.migrate_works

    def notify(self, title, message, image=None):
        self.sent.append((title, message))
        return True


@pytest.fixture
def world(monkeypatch):
    world = World()
    monkeypatch.setattr(update_kit, "latest_tag", world.latest_tag)
    monkeypatch.setattr(update_kit, "install_kind", lambda dist: ("uv", "/tools/ai-accounts"))
    monkeypatch.setattr(u, "package_version", lambda: world.installed)
    monkeypatch.setattr(u, "IS_WINDOWS", False)
    monkeypatch.setattr(au, "_installed_version", lambda: world.installed)
    monkeypatch.setattr(au, "_run_update", world.update)
    monkeypatch.setattr(au, "_migrate", world.migrate)
    monkeypatch.setattr(au, "_apply_new_job", lambda: world.applied.append((world.installed, len(world.sent))))
    monkeypatch.setattr(aw, "notify", world.notify)
    aw.save_config({"auto_update": True, "auto_update_interval": "30m", "language": "en"})
    return world


def log_text() -> str:
    return au.log_path().read_text(encoding="utf-8")


# ── when it checks ───────────────────────────────────────────────────────────


def test_it_is_on_by_default_and_does_nothing_once_turned_off(world):
    assert aw.DEFAULTS["auto_update"] is True
    aw.save_config({"auto_update": False})
    au.run_once(T0)
    assert (world.checks, world.updates) == (0, 0)


def test_hours_of_missed_checks_become_one_check_at_boot(world):
    world.latest = "v9.0.0"
    au.run_once(T0)
    boot = T0 + 2 * HOUR  # four 30-minute checks were missed while powered off
    for second in (0, 5, 60, 15 * MIN):
        au.run_once(boot + second)
    assert world.checks == 2


def test_checks_follow_the_interval_even_when_ticks_land_a_little_early(world):
    world.latest = "v9.0.0"
    for tick in range(9):  # 15-minute ticks over two hours, each a few seconds early
        au.run_once(T0 + tick * (15 * MIN - 3))
    assert world.checks == 5


def test_a_clock_moved_back_does_not_stop_the_checks(world):
    world.latest = "v9.0.0"
    au.run_once(T0)
    au.run_once(T0 - 30 * 24 * HOUR)
    assert world.checks == 2


def test_no_network_at_boot_is_not_counted_as_a_check(world):
    world.latest = update_kit.UpdateError("could not resolve host")
    au.run_once(T0)
    world.latest = "v9.1.0"
    au.run_once(T0 + MIN)
    assert (world.checks, world.updates) == (2, 1)
    assert "could not resolve host" in log_text()


@pytest.mark.parametrize(
    ("interval", "tick"), [("1m", MIN), ("5m", 5 * MIN), ("15m", 15 * MIN), ("1h", 15 * MIN), ("1d", 15 * MIN)]
)
def test_the_job_wakes_often_enough_to_retry_soon_after_an_offline_boot(world, interval, tick):
    aw.save_config({"auto_update_interval": interval})
    assert au.tick_sec() == tick


def test_a_hand_edited_interval_falls_back_to_the_default(world):
    aw.config_path().write_text(json.dumps({"auto_update": True, "auto_update_interval": "soon"}), encoding="utf-8")
    world.latest = "v9.0.0"
    au.run_once(T0)
    au.run_once(T0 + 45 * MIN)
    assert world.checks == 1  # the default is one hour


# ── what it installs ─────────────────────────────────────────────────────────


def test_a_newer_release_is_installed_once_and_announced(world):
    au.run_once(T0)
    au.run_once(T0 + 30 * MIN)
    assert world.updates == 1
    assert world.sent == [(
        "⬆️ Updated",
        "✅ ai-accounts 9.0.0 → 9.1.0 (uv)\n\n"
        "📝 What changed: https://github.com/weskao/ai-accounts/releases/tag/v9.1.0",
    )]
    assert world.migrations == 0  # `update` already did it
    assert "9.0.0 → 9.1.0" in log_text()


def test_the_new_version_registers_its_own_job_after_everything_is_saved_and_said(world):
    """The new release may define the job differently, and re-registering can kill this very run."""
    au.run_once(T0)
    assert world.applied == [("9.1.0", 1)]
    assert "pending" not in json.loads(au.state_path().read_text(encoding="utf-8"))


def test_an_update_with_unfinished_setup_still_registers_the_new_job(world):
    world.exit_code = 1
    au.run_once(T0)
    assert world.applied == [("9.1.0", 1)]


def test_an_update_found_finished_on_the_next_run_registers_the_new_job(world, monkeypatch):
    monkeypatch.setattr(u, "IS_WINDOWS", True)  # there the installer runs after this process exits
    au.run_once(T0)
    assert world.applied == []
    au.run_once(T0 + 15 * MIN)
    assert world.applied == [("9.1.0", 1)]


def test_a_failed_update_leaves_the_job_alone(world):
    world.install_works, world.exit_code = False, 1
    au.run_once(T0)
    assert world.applied == []


def test_the_new_job_is_registered_by_a_new_process_running_the_new_code(monkeypatch):
    ran = []
    monkeypatch.setattr(u, "run_logged", lambda cmd, log, *, timeout: ran.append(cmd) or 0)
    REAL_APPLY()
    assert ran == [[sys.executable, "-m", "ai_accounts.auto_update", "sync"]]


def test_the_sync_command_makes_the_job_match_the_settings(monkeypatch):
    synced = []
    monkeypatch.setenv(migrations.BACKGROUND_ENV, "")
    monkeypatch.setenv("PATH", os.environ["PATH"])
    monkeypatch.setattr(au, "sync", lambda: synced.append(True))
    assert au.main(["sync"]) == 0
    assert synced == [True]


def test_no_new_release_is_logged_but_never_announced(world):
    world.latest = "v9.0.0"
    au.run_once(T0)
    assert (world.updates, world.sent) == (0, [])
    assert "9.0.0" in log_text()


def test_it_never_downgrades_a_newer_build(world):
    world.latest = "v8.9.0"
    au.run_once(T0)
    assert world.updates == 0


def test_a_release_the_user_skipped_is_not_installed(world):
    update_check.skip_version(aw.config_path().with_name("update-check.json"), "v9.1.0")
    au.run_once(T0)
    assert world.updates == 0
    world.latest = "v9.2.0"
    au.run_once(T0 + HOUR)
    assert world.installed == "9.2.0"


@pytest.mark.parametrize("kind", ["dev", "unknown"])
def test_a_checkout_or_unmanaged_install_is_left_alone(world, monkeypatch, kind):
    monkeypatch.setattr(update_kit, "install_kind", lambda dist: (kind, None))
    au.run_once(T0)
    assert (world.updates, world.sent) == (0, [])
    assert "v9.1.0" in log_text()


# ── when it goes wrong ───────────────────────────────────────────────────────


def test_a_failing_release_is_announced_once_and_retried_at_most_hourly(world):
    aw.save_config({"auto_update_interval": "1m"})
    world.install_works, world.exit_code = False, 1
    for minute in range(0, 121):
        au.run_once(T0 + minute * MIN)
    assert world.updates == 3  # at 0, 60 and 120 minutes
    log = str(au.log_path()).replace(str(Path.home()), "~", 1)
    assert world.sent == [(
        "❌ Update failed",
        "❌ ai-accounts still 9.0.0 (uv)\n💡 Update by hand: ai-accounts update\n"
        f"🔁 Will retry 9.1.0 automatically\n\n📄 Log: {log}",
    )]


def test_a_retry_that_works_is_announced(world):
    world.install_works, world.exit_code = False, 1
    au.run_once(T0)
    world.install_works, world.exit_code = True, 0
    au.run_once(T0 + 2 * HOUR)
    assert ["9.0.0 → 9.1.0" in body for _, body in world.sent] == [False, True]


def test_a_new_release_is_tried_right_after_another_one_failed(world):
    world.install_works, world.exit_code = False, 1
    au.run_once(T0)
    world.latest, world.install_works, world.exit_code = "v9.1.1", True, 0
    au.run_once(T0 + 30 * MIN)
    assert world.installed == "9.1.1"


def test_an_installed_release_whose_setup_failed_says_how_to_finish(world):
    world.exit_code, world.migrate_works = 1, False  # the package went in; `migrate` did not, twice
    au.run_once(T0)
    log = str(au.log_path()).replace(str(Path.home()), "~", 1)
    assert world.sent == [(
        "⚠️ Updated, setup not finished",
        f"✅ ai-accounts 9.0.0 → 9.1.0 (uv)\n💡 Please run: ai-accounts migrate\n\n📄 Log: {log}",
    )]


def test_a_failed_setup_is_run_again_before_the_user_is_asked_to(world):
    world.exit_code = 1
    au.run_once(T0)
    assert world.migrations == 1
    assert [title for title, _ in world.sent] == ["⬆️ Updated"]


def test_the_result_is_reported_once_when_two_runs_find_it(world, monkeypatch):
    """cron starts a run per minute, also while another one is still finishing the setup."""
    monkeypatch.setattr(u, "IS_WINDOWS", True)
    au.run_once(T0)
    monkeypatch.setattr(au, "_SETTLE_WAIT_SEC", 0)

    def migrate():
        au.run_once(T0 + MIN)
        return world.migrate()

    monkeypatch.setattr(au, "_migrate", migrate)
    au.run_once(T0 + MIN)
    assert (world.migrations, len(world.sent)) == (1, 1)


def test_the_setup_runs_as_the_installed_release(monkeypatch):
    ran = []
    monkeypatch.setattr(u, "run_logged", lambda cmd, log, *, timeout, env: ran.append((cmd, env)) or 0)
    assert au._migrate() is True
    assert ran == [([sys.executable, "-m", "ai_accounts.ai_accounts", "migrate"], {migrations.PATH_RUNTIME_ENV: "1"})]


def test_an_update_waits_for_a_timer_tick_and_does_not_count_as_checked(world, monkeypatch):
    monkeypatch.setattr(au, "_LOCK_WAIT_SEC", 0)
    with u.file_lock(aw.update_lock_path(), timeout=0):
        au.run_once(T0)
    assert world.updates == 0
    au.run_once(T0 + MIN)
    assert world.updates == 1


def test_timer_ticks_are_locked_out_while_it_installs(world, monkeypatch):
    seen = []

    def update():
        with u.file_lock(aw.update_lock_path(), timeout=0) as free:
            seen.append(free)
        return world.update()

    monkeypatch.setattr(au, "_run_update", update)
    au.run_once(T0)
    assert seen == [False]


# ── an install that finishes later (Windows, a hang, a power cut) ────────────


def test_windows_reports_the_result_on_the_tick_after_the_background_install(world, monkeypatch):
    monkeypatch.setattr(u, "IS_WINDOWS", True)
    world.install_works = False  # update-kit installs after our process exits
    au.run_once(T0)
    au.run_once(T0 + MIN)
    assert (world.sent, world.updates) == ([], 1)
    world.installed = "9.1.0"
    au.run_once(T0 + 2 * MIN)
    assert ["9.0.0 → 9.1.0" in body for _, body in world.sent] == [True]
    assert world.migrations == 1  # the installer ran alone: nothing had applied the new version yet


def test_an_interrupted_install_is_reported_as_failed_after_the_limit(world):
    world.install_works, world.exit_code = False, None  # still running when we stopped waiting
    au.run_once(T0)
    assert world.sent == []
    au.run_once(T0 + 16 * MIN)
    assert len(world.sent) == 1 and world.updates == 1


# ── wording, log ─────────────────────────────────────────────────────────────


def test_notifications_follow_the_configured_language(world):
    aw.save_config({"language": "zh-TW"})
    i18n.refresh()
    au.run_once(T0)
    assert world.sent == [(
        "⬆️ 已更新",
        "✅ ai-accounts 9.0.0 → 9.1.0（uv）\n\n"
        "📝 更新內容：https://github.com/weskao/ai-accounts/releases/tag/v9.1.0",
    )]


@pytest.mark.parametrize(
    ("kind", "via"), [("uv", " (uv)"), ("pipx", " (pipx)"), ("unknown", ""), ("dev", "")]
)
@pytest.mark.parametrize("works", [True, False])
def test_only_a_detected_manager_is_named(world, monkeypatch, kind, via, works):
    monkeypatch.setattr(update_kit, "install_kind", lambda dist: (kind, None))
    world.installed = "9.1.0" if works else "9.0.0"
    state = {"pending": {"version": "v9.1.0", "from": "9.0.0", "at": T0}}
    assert au._settle(state, T0, 0 if works else 1)
    line = "✅ ai-accounts 9.0.0 → 9.1.0" if works else "❌ ai-accounts still 9.0.0"
    assert world.sent[0][1].splitlines()[0] == line + via


def test_the_log_is_size_capped(world):
    world.latest = "v9.0.0"
    au.log_path().write_text("x" * (u.LOG_MAX_BYTES + 1), encoding="utf-8")
    au.run_once(T0)
    assert au.log_path().stat().st_size < 1000
    assert au.log_path().with_name("auto-update.log.1").stat().st_size > u.LOG_MAX_BYTES


def test_a_crash_ends_up_in_the_log(world, monkeypatch):
    # launchd throws the job's stderr away, so a traceback there is never seen.
    monkeypatch.setenv("PATH", os.environ["PATH"])  # main() changes both; undone afterwards
    monkeypatch.setenv(migrations.BACKGROUND_ENV, "")
    monkeypatch.setattr(update_kit, "latest_tag", lambda *a, **k: 1 / 0)
    assert au.main(["run"]) == 1
    assert "ZeroDivisionError" in log_text()


# ── the real child processes ─────────────────────────────────────────────────


def test_the_update_runs_in_its_own_session_and_writes_to_the_log(monkeypatch, tmp_path):
    # `launchctl unload` kills the job's process group; the install must survive it.
    script = tmp_path / "fake_update.py"
    script.write_text(
        "import os\nprint('更新中', getattr(os, 'getsid', lambda _: -1)(0), flush=True)\nraise SystemExit(3)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(au, "_UPDATE_CMD", [sys.executable, str(script)])
    assert au._run_update() == 3
    word, session = log_text().split()
    assert word == "更新中"
    if os.name != "nt":
        assert int(session) != os.getsid(0)


def test_a_hung_update_is_left_running_not_killed_halfway(monkeypatch, tmp_path):
    done = tmp_path / "done"
    script = tmp_path / "slow_update.py"
    script.write_text(
        f"import pathlib, time\ntime.sleep(1)\npathlib.Path({str(done)!r}).write_text('ok')\n", encoding="utf-8"
    )
    monkeypatch.setattr(au, "_UPDATE_CMD", [sys.executable, str(script)])
    monkeypatch.setattr(au, "_INSTALL_LIMIT_SEC", 0.1)
    assert au._run_update() is None
    deadline = time.monotonic() + 20
    while not done.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert done.exists()


def test_the_installed_version_is_asked_of_the_install_itself():
    assert au._installed_version() == u.package_version()


# ── the OS job follows the setting ───────────────────────────────────────────


@pytest.fixture
def jobs(monkeypatch):
    """Records what the scheduler was asked to do for the auto-update job."""

    class Jobs:
        installed = False
        calls: list[object] = []

        def install(self, interval_sec=None, job=at.AUTOSWITCH):
            assert job is au.JOB
            self.installed = True
            self.calls.append(interval_sec)

        def uninstall(self, job=at.AUTOSWITCH):
            assert job is au.JOB
            self.installed = False
            self.calls.append("removed")

        def status(self, job=at.AUTOSWITCH):
            return "installed" if job is au.JOB and self.installed else "not installed"

    fake = Jobs()
    fake.calls = []
    monkeypatch.setattr(au, "sync", REAL_SYNC)
    for name in ("install", "uninstall", "status"):
        monkeypatch.setattr(at, name, getattr(fake, name))
    return fake


def save(updates):
    from ai_accounts import config_menu

    config_menu._save_config(updates)


def test_a_new_job_waits_one_interval_so_it_can_still_be_turned_off(jobs, monkeypatch):
    checks = []
    monkeypatch.setattr(update_kit, "latest_tag", lambda *a, **k: checks.append(1) or "v0.0.1")
    monkeypatch.setattr(au.time, "time", lambda: T0)
    au.sync()  # nothing chosen: on by default, every hour
    au.run_once(T0 + 30 * MIN)
    assert checks == []
    au.run_once(T0 + HOUR)
    assert checks == [1]


def test_registering_the_job_again_does_not_restart_its_clock(jobs, monkeypatch):
    monkeypatch.setattr(au.time, "time", lambda: T0)
    au.sync()
    monkeypatch.setattr(au.time, "time", lambda: T0 + 30 * MIN)
    au.sync()
    assert json.loads(au.state_path().read_text(encoding="utf-8"))["checked_at"] == T0


def test_turning_it_on_and_off_adds_and_removes_the_job(jobs):
    save({"auto_update": True})
    save({"auto_update_interval": "5m"})
    save({"auto_update": False})
    assert jobs.calls == [15 * MIN, 5 * MIN, "removed"]


def test_changing_the_frequency_while_off_registers_nothing(jobs):
    save({"auto_update": False})
    save({"auto_update_interval": "5m"})
    save({"layout": "narrow"})
    assert jobs.calls == []


def test_setting_it_on_again_repairs_a_missing_job(jobs):
    save({"auto_update": True})
    jobs.installed = False
    save({"auto_update": True})
    assert jobs.installed


def test_a_scheduler_failure_is_shown_not_raised(jobs, monkeypatch, capsys):
    from ai_accounts import config_menu

    def broken(interval_sec=None, job=None):
        raise subprocess.CalledProcessError(5, ["launchctl", "load"])

    monkeypatch.setattr(at, "install", broken)
    assert config_menu.cmd_config_set("auto_update", "true") == 1
    assert "launchctl" in capsys.readouterr().err
    saver = config_menu._Saver()
    saver.submit({"auto_update": True})
    assert "launchctl" in saver.close()


# ── the settings themselves ──────────────────────────────────────────────────


def test_every_frequency_choice_has_a_length_and_a_readable_name():
    field = config_schema.field("auto_update_interval")
    assert field.default == "1h"
    assert field.choices == ("1m", "5m", "15m", "30m", "1h", "3h", "6h", "12h", "1d")
    seconds = [config_schema.UPDATE_INTERVALS[choice] for choice in field.choices]
    assert seconds == [60, 300, 900, 1800, 3600, 10800, 21600, 43200, 86400]
    assert field.display_value("30m", "zh-TW") == "30 分鐘"
    assert field.display_value("1d", "zh-TW") == "1 天"
    with pytest.raises(ValueError):
        field.parse("2h")


@pytest.mark.parametrize(
    ("key", "english", "chinese"),
    [
        ("token_refresh", "Automatic token refresh", "Token 自動續期"),
        ("update_check", "Announce new ai-accounts versions", "ai-accounts 新版本提示"),
        ("auto_update", "Update ai-accounts automatically", "ai-accounts 版本自動更新"),
        ("auto_update_interval", "↳ Version check interval", "↳ 版本檢查間隔"),
    ],
)
def test_each_name_says_what_is_updated(key, english, chinese):
    """A bare "Automatic updates" could mean the AI CLIs, the tokens or this tool."""
    field = config_schema.field(key)
    assert field.display_label("en") == english
    assert field.display_label("zh-TW") == chinese


def test_the_notification_setting_is_not_described_as_switch_only():
    field = config_schema.field("notify")
    assert "switch" not in field.display_help("en")
    assert "切換" not in field.display_help("zh-TW")
