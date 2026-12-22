"""A second scheduled job must live beside the autoswitch timer, never on top of it.

Every scheduler command is recorded and HOME is a temp dir: nothing here may
touch the real LaunchAgents, systemd units, crontab or Task Scheduler.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys

import pytest

from ai_accounts import _utils as u
from ai_accounts import auto_update, cli_update, config_menu, migrations
from ai_accounts import autoswitch as aw
from ai_accounts import autoswitch_timer as at

REAL_SYNC = {module: module.sync for module in (auto_update, cli_update)}  # conftest stubs them out
JOB = at.Job("com.example.second", "ai_accounts.second", "# example-second", "example second")


@pytest.fixture
def scheduler(monkeypatch, tmp_path):
    """Records scheduler commands and keeps a fake crontab."""

    class Scheduler:
        calls: list[list[str]] = []
        crontab = ""

        def run(self, cmd, **kwargs):
            self.calls.append(list(cmd))
            if cmd == ["crontab", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=self.crontab, stderr="")
            if cmd == ["crontab", "-"]:
                self.crontab = kwargs["input"]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    fake = Scheduler()
    fake.calls = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(u, "run", fake.run)
    monkeypatch.setattr(at, "_tcc_blocked_source", lambda: None)
    return fake


def on(monkeypatch, platform: str, *, systemctl: bool = True) -> None:
    for name in ("IS_MACOS", "IS_LINUX", "IS_WINDOWS"):
        monkeypatch.setattr(u, name, name == f"IS_{platform}")
    monkeypatch.setattr(u, "have", lambda tool: systemctl)


def test_macos_job_gets_its_own_plist_and_leaves_the_timer_alone(monkeypatch, scheduler, tmp_path):
    on(monkeypatch, "MACOS")
    at.install(300)
    at.install(900, JOB)
    agents = tmp_path / "Library" / "LaunchAgents"
    plist = plistlib.loads((agents / "com.example.second.plist").read_bytes())
    assert plist["Label"] == "com.example.second"
    assert plist["ProgramArguments"][1:] == ["-m", "ai_accounts.second", "run"]
    assert (plist["StartInterval"], plist["RunAtLoad"]) == (900, True)
    at.uninstall(JOB)
    assert (at.status(), at.status(JOB)) == ("installed", "not installed")


def test_systemd_job_gets_its_own_units(monkeypatch, scheduler, tmp_path):
    on(monkeypatch, "LINUX")
    at.install(300)
    at.install(900, JOB)
    units = tmp_path / ".config" / "systemd" / "user"
    assert "OnUnitActiveSec=900" in (units / "com.example.second.timer").read_text(encoding="utf-8")
    assert "-m ai_accounts.second run" in (units / "com.example.second.service").read_text(encoding="utf-8")
    assert ["systemctl", "--user", "restart", "com.example.second.timer"] in scheduler.calls
    at.uninstall(JOB)
    assert (at.status(), at.status(JOB)) == ("installed", "not installed")


def test_cron_job_lines_do_not_replace_the_timers(monkeypatch, scheduler):
    on(monkeypatch, "LINUX", systemctl=False)
    at.install(300)
    at.install(900, JOB)
    assert scheduler.crontab.count(at.CRON_TAG) == 2  # */N and @reboot
    assert scheduler.crontab.count("# example-second") == 2
    assert "*/15 * * * * " in scheduler.crontab
    at.uninstall(JOB)
    assert (at.status(), at.status(JOB)) == ("installed", "not installed")


def test_windows_job_uses_its_own_task_name(monkeypatch, scheduler):
    on(monkeypatch, "WINDOWS")
    at.install(900, JOB)
    at.status(JOB)
    at.uninstall(JOB)
    create, query, delete = scheduler.calls
    assert create[create.index("/TN") + 1] == "com.example.second"
    assert "ai_accounts.second run" in create[create.index("/TR") + 1]
    assert create[create.index("/MO") + 1] == "15"
    assert "com.example.second" in query and "com.example.second" in delete


@pytest.mark.parametrize(
    ("platform", "footer"),
    [("MACOS", "launchd: com.example.second"), ("WINDOWS", "Task Scheduler: com.example.second")],
)
def test_the_telegram_footer_names_the_job_that_sent_it(monkeypatch, scheduler, platform, footer):
    on(monkeypatch, platform)
    assert at._scheduler_footer(JOB).strip() == footer


# ── a changed setting reaches the scheduler of every platform at once ────────


def registered_minutes(platform: str, scheduler, home, job: at.Job) -> int:
    """The interval the OS now runs *job* at, read from what was really handed to it."""
    if platform == "MACOS":
        plist = home / "Library" / "LaunchAgents" / f"{job.label}.plist"
        verbs = [c[1] for c in scheduler.calls if str(plist) in c]
        assert verbs in (["load"], ["load", "unload", "load"])  # launchd keeps the old interval otherwise
        return plistlib.loads(plist.read_bytes())["StartInterval"] // 60
    if platform == "SYSTEMD":
        assert [c[-2:] for c in scheduler.calls][-1] == ["restart", f"{job.label}.timer"]
        assert ["systemctl", "--user", "daemon-reload"] in scheduler.calls
        unit = (home / ".config" / "systemd" / "user" / f"{job.label}.timer").read_text(encoding="utf-8")
        return int(unit.split("OnUnitActiveSec=")[1].split()[0]) // 60
    if platform == "CRON":
        line, reboot = [line for line in scheduler.crontab.splitlines() if job.cron_tag in line]
        assert reboot.startswith("@reboot ")
        return int(line.split()[0].removeprefix("*/"))
    create = [c for c in scheduler.calls if "/Create" in c and job.label in c][-1]
    return int(create[create.index("/MO") + 1])


@pytest.mark.parametrize("platform", ["MACOS", "SYSTEMD", "CRON", "WINDOWS"])
@pytest.mark.parametrize(
    ("job", "switch", "interval", "before", "after"),
    [
        (at.AUTOSWITCH, None, "timer_interval_min", 5, 3),
        (auto_update.JOB, "auto_update", "auto_update_interval", "15m", "5m"),
        (cli_update.JOB, "cli_update", "cli_update_interval", "15m", "1m"),
    ],
    ids=["timer", "ai-accounts", "ai-clis"],
)
def test_a_new_interval_is_registered_as_soon_as_it_is_saved(
    monkeypatch, scheduler, tmp_path, platform, job, switch, interval, before, after
):
    on(monkeypatch, {"SYSTEMD": "LINUX", "CRON": "LINUX"}.get(platform, platform), systemctl=platform != "CRON")
    for module, sync in REAL_SYNC.items():
        monkeypatch.setattr(module, "sync", sync)

    def minutes(value):
        return int(str(value).rstrip("m"))

    if switch is None:
        at.install(job=job)
    else:
        config_menu._save_config({switch: True, interval: before})
    assert registered_minutes(platform, scheduler, tmp_path, job) == minutes(before)
    config_menu._save_config({interval: after})
    assert registered_minutes(platform, scheduler, tmp_path, job) == minutes(after)
    if switch is not None:
        config_menu._save_config({switch: False})
        if platform == "WINDOWS":
            assert scheduler.calls[-1] == ["schtasks", "/Delete", "/TN", job.label, "/F"]
        else:
            assert at.status(job) == "not installed"


def test_scheduler_output_is_only_ever_written_through_stderr(capfd, monkeypatch):
    """A child writing to the terminal itself would tear the config menu's frame."""
    said: list[str] = []
    monkeypatch.setattr(u, "log_yellow", said.append)
    script = "import sys; print('SUCCESS'); print('Load failed: 5', file=sys.stderr); sys.exit(3)"
    at._run_scheduler([sys.executable, "-c", script])
    with pytest.raises(subprocess.CalledProcessError):
        at._run_scheduler([sys.executable, "-c", script], check=True)
    assert said == ["Load failed: 5"] * 2
    assert capfd.readouterr() == ("", "")


# ── a tick never overlaps an update ──────────────────────────────────────────


@pytest.fixture(autouse=True)
def _restore_environment(monkeypatch):
    """``main(["run"])`` changes both for its children; undo it afterwards."""
    monkeypatch.setenv("PATH", os.environ["PATH"])
    monkeypatch.setenv(migrations.BACKGROUND_ENV, "")


def test_a_tick_is_skipped_while_an_update_replaces_the_program(monkeypatch):
    # A tick mid-token-refresh when its own venv is swapped could lose a rotated token.
    ran = []
    monkeypatch.setattr(at, "run_once", lambda: ran.append("tick") or 0)
    with u.file_lock(aw.update_lock_path(), timeout=0) as locked:
        assert locked
        assert at.main(["run"]) == 0
    assert ran == []
    assert at.main(["run"]) == 0
    assert ran == ["tick"]


def test_a_running_tick_holds_the_lock_an_update_waits_for(monkeypatch):
    seen = []

    def tick():
        with u.file_lock(aw.update_lock_path(), timeout=0) as locked:
            seen.append(locked)
        return 0

    monkeypatch.setattr(at, "run_once", tick)
    at.main(["run"])
    assert seen == [False]
