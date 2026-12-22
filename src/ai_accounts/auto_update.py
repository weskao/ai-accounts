"""Unattended ``ai-accounts update``, run by an OS job of its own.

The job exists only while the ``auto_update`` setting is on (:func:`sync`, called
whenever that setting or its frequency is saved). It wakes at least every 15
minutes and decides from the time of the last *successful* check whether one is
due, so a machine that was off for hours checks once at boot — never once per
missed slot — and a boot without network is retried soon instead of a day later.

A newer release is installed by a separate ``ai-accounts update`` process in its
own session, because that update replaces this very venv and re-registers OS
jobs. It holds :func:`ai_accounts.autoswitch.update_lock_path` throughout, which
keeps the autoswitch timer from starting a token refresh in the middle of it.

State: ``auto-update-state.json`` beside the config (``checked_at``, the
``pending`` install, the last ``failed`` release). Log: ``auto-update.log``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import update_kit

from . import _utils as u
from . import autoswitch as aw
from . import autoswitch_timer as at
from . import config_schema, i18n, migrations, update_check

JOB = at.Job(
    "com.ai_accounts.autoupdate", "ai_accounts.auto_update", "# ai-accounts-autoupdate", "ai-accounts auto-update"
)
_CHECK_TIMEOUT_SEC = 20
_LOCK_WAIT_SEC = 10 * 60  # a timer tick refreshing every provider's token can take minutes
_SETTLE_WAIT_SEC = 60
_INSTALL_LIMIT_SEC = 15 * 60
_MIGRATE_LIMIT_SEC = 5 * 60
_RETRY_FAILED_SEC = 60 * 60
_MANAGERS = ("uv", "pipx")  # the install kinds `update` can upgrade; the others name no manager
_UPDATE_CMD = [sys.executable, "-m", "ai_accounts.ai_accounts", "update"]
_MIGRATE_CMD = [sys.executable, "-m", "ai_accounts.ai_accounts", "migrate"]


def state_path() -> Path:
    return aw.config_path().with_name("auto-update-state.json")


def log_path() -> Path:
    return aw.config_path().with_name("auto-update.log")


def _log(text: str) -> None:
    u.append_log(log_path(), text)


def _interval_sec() -> int:
    return config_schema.interval_sec("auto_update_interval", aw.stored_config())


def tick_sec() -> int:
    """How often the OS wakes the job; whether a check is due is decided on waking."""
    return min(_interval_sec(), u.MAX_TICK_SEC)


def sync() -> None:
    """Make the OS job match the settings: registered while on, gone while off.

    A job that is new here starts its clock now, so nothing is installed until one
    interval later: the setting is on by default and can still be turned off.
    """
    present = at.status(JOB) == "installed"
    if not aw.config_flag("auto_update", aw.stored_config()):
        if present:
            at.uninstall(JOB)
        return
    if not present:
        u.atomic_write_json(state_path(), {**aw._read_json(state_path()), "checked_at": time.time()})
    at.install(tick_sec(), JOB)


def _reason_to_wait(latest: str, state: dict, now: float) -> str | None:
    """Why *latest* must not be installed now, or None when it should be."""
    current = u.package_version()
    if update_check.version_tuple(latest) <= update_check.version_tuple(current):
        return f"{current} is up to date (newest release: {latest})"
    if update_check.is_skipped(latest):
        return f"{latest} is available but was skipped by the user"
    kind = update_kit.install_kind(update_check.DIST)[0]
    if kind not in _MANAGERS:  # `update` would replace a checkout with the release
        return f"{latest} is available, but a {kind} install is never updated automatically"
    failed = state.get("failed") or {}
    if failed.get("version") == latest and 0 <= now - failed["at"] < _RETRY_FAILED_SEC:
        return f"{latest} failed to install earlier; next try within the hour"
    return None


def _run_update() -> int | None:
    return u.run_logged(_UPDATE_CMD, log_path(), timeout=_INSTALL_LIMIT_SEC)


def _migrate() -> bool:
    """Let the installed release migrate the data and repair the hooks and the other jobs."""
    env = {migrations.PATH_RUNTIME_ENV: "1"}  # it IS the installed runtime
    return u.run_logged(_MIGRATE_CMD, log_path(), timeout=_MIGRATE_LIMIT_SEC, env=env) == 0


def _apply_new_job() -> None:
    """Register the job again as the installed release defines it.

    In a new process, because this one still runs the old code; and last of all,
    because launchd ends this run when its job is replaced. The new process is in
    a session of its own, so it outlives that; systemd needs it waited for.
    """
    code = u.run_logged([sys.executable, "-m", JOB.module, "sync"], log_path(), timeout=60)
    if code != 0:
        _log("re-registering the update job failed; run: ai-accounts config set auto_update true")


def _installed_version() -> str:
    """What is installed now, asked of a new process: this one still runs the old code."""
    try:
        done = u.run(
            [sys.executable, "-m", "ai_accounts.ai_accounts", "--version"], capture_output=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.split()[-1] if done.returncode == 0 and done.stdout.split() else ""


def _settle(state: dict, now: float, code: int | None = None) -> bool:
    """Report how the ``pending`` install ended; False while it may still be running.

    *code* is the update's exit status when this process saw it end. Without one
    (Windows installs after we exit; a power cut) the installed version decides.
    The caller holds the update lock, so one run at a time gets here.
    """
    pending = state["pending"]
    old, new = pending["from"], pending["version"].lstrip("v")
    installed = update_check.version_tuple(_installed_version()) or ()
    if installed >= update_check.version_tuple(new):
        # 0: `update` migrated too. Otherwise that failed, or the install outlived the
        # process that would have done it. Before `pending` goes: a power cut repeats it.
        done = code == 0 or _migrate()
        del state["pending"]
        state.pop("failed", None)
        u.atomic_write_json(state_path(), state)
        _log(f"updated {old} → {new}" + ("" if done else ", but its setup did not finish; run: ai-accounts migrate"))
        outcome = "updated" if done else "partial"
    elif code is None and 0 <= now - pending["at"] < _INSTALL_LIMIT_SEC:
        return False
    else:
        del state["pending"]
        repeated = (state.get("failed") or {}).get("version") == pending["version"]
        state["failed"] = {"version": pending["version"], "at": now}
        u.atomic_write_json(state_path(), state)
        _log(f"update {old} → {new} failed" + ("" if code is None else f" (exit {code})"))
        if repeated:
            return True
        outcome = "failed"
    kind = update_kit.install_kind(update_check.DIST)[0]
    manager = kind if kind in _MANAGERS else ""
    if outcome == "failed":
        line = at.update_line("failed", update_check.DIST, old, manager=manager, command="ai-accounts update")
        at.announce_update(outcome, f"{line}\n{i18n.t('notify.update.retry', new=new)}", log=log_path())
        return True
    line = at.update_line("updated", update_check.DIST, old, manager=manager, new=new)
    if outcome == "partial":
        at.announce_update(outcome, f"{line}\n{i18n.t('notify.update.migrate')}", log=log_path())
    else:
        url = f"https://github.com/{update_check.REPO}/releases/tag/{pending['version']}"
        at.announce_update(outcome, line, i18n.t("notify.update.changes", url=url))
    _apply_new_job()
    return True


def run_once(now: float | None = None) -> int:
    """One wake-up: at most one check, and at most one install."""
    now = time.time() if now is None else now
    if not aw.config_flag("auto_update", aw.stored_config()):
        return 0
    state = aw._read_json(state_path())
    if state.get("pending"):
        with u.file_lock(aw.update_lock_path(), timeout=_SETTLE_WAIT_SEC) as free:
            state = aw._read_json(state_path())  # the run that held the lock may have settled it
            if not free or (state.get("pending") and not _settle(state, now)):
                return 0
    if not u.check_due(state.get("checked_at"), now, _interval_sec(), tick_sec()):
        return 0
    try:
        latest = update_kit.latest_tag(update_check.REPO, timeout=_CHECK_TIMEOUT_SEC)
    except update_kit.UpdateError as exc:
        _log(f"check failed, trying again on the next run: {exc}")
        return 0
    state["checked_at"] = now
    if reason := _reason_to_wait(latest, state, now):
        u.atomic_write_json(state_path(), state)
        _log(reason)
        return 0
    with u.file_lock(aw.update_lock_path(), timeout=_LOCK_WAIT_SEC) as free:
        if not free:
            _log(f"{latest} is available, but a timer tick is still running; trying again on the next run")
            return 0
        current = u.package_version()
        state["pending"] = {"version": latest, "from": current, "at": now}
        u.atomic_write_json(state_path(), state)
        _log(f"updating {current} → {latest.lstrip('v')}")
        code = _run_update()
        if code is not None and not u.IS_WINDOWS:  # Windows installs only after this process exits
            _settle(state, now, code)
    return 0


def _sync_command() -> int:
    sync()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """``run`` is what the scheduler invokes, ``sync`` what a finished update does."""
    return at.job_main(JOB, argv, {"run": run_once, "sync": _sync_command}, _log)


if __name__ == "__main__":
    os.environ["AI_ACCOUNTS_SCHEDULER_FOOTER"] = at._scheduler_footer(JOB)
    raise SystemExit(main())
