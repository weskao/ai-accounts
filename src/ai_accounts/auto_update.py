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
import traceback
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import update_kit

from . import _utils as u
from . import autoswitch as aw
from . import autoswitch_timer as at
from . import config_schema, i18n, migrations, update_check

JOB = at.Job(
    "com.ai_accounts.autoupdate", "ai_accounts.auto_update", "# ai-accounts-autoupdate", "ai-accounts auto-update"
)
_INTERVAL_FIELD = config_schema.field("auto_update_interval")
# Longest sleep between wake-ups, whatever the frequency: how soon an offline
# boot is retried. Also keeps the cron fallback under its 59-minute limit.
_MAX_TICK_SEC = 15 * 60
_CHECK_TIMEOUT_SEC = 20
_LOCK_WAIT_SEC = 10 * 60  # a timer tick refreshing every provider's token can take minutes
_INSTALL_LIMIT_SEC = 15 * 60
_RETRY_FAILED_SEC = 60 * 60
_LOG_MAX_BYTES = 512 * 1024
_UPDATE_CMD = [sys.executable, "-m", "ai_accounts.ai_accounts", "update"]


def state_path() -> Path:
    return aw.config_path().with_name("auto-update-state.json")


def log_path() -> Path:
    return aw.config_path().with_name("auto-update.log")


def _log(text: str) -> None:
    """Append one line; past the size cap the old log moves to ``.log.1`` first."""
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
        os.replace(path, path.with_name(path.name + ".1"))
    with path.open("a", encoding="utf-8") as log:
        log.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {text}\n")


def _config() -> dict:
    """The config file alone: ``load_config`` would also read the keychain on every tick."""
    return {**aw.DEFAULTS, **aw._read_json(aw.config_path())}


def _interval_sec() -> int:
    seconds = config_schema.UPDATE_INTERVALS
    return seconds.get(str(_config().get(_INTERVAL_FIELD.key)), seconds[_INTERVAL_FIELD.default])


def tick_sec() -> int:
    """How often the OS wakes the job; whether a check is due is decided on waking."""
    return min(_interval_sec(), _MAX_TICK_SEC)


def sync() -> None:
    """Make the OS job match the settings: registered while on, gone while off."""
    if aw.config_flag("auto_update", _config()):
        at.install(tick_sec(), JOB)
    elif at.status(JOB) == "installed":
        at.uninstall(JOB)


def _due(state: dict, now: float) -> bool:
    checked = state.get("checked_at")
    if not isinstance(checked, (int, float)) or checked > now:  # never, or the clock moved back
        return True
    return now - checked >= _interval_sec() - tick_sec() / 2  # a tick may land a little early


def _reason_to_wait(latest: str, state: dict, now: float) -> str | None:
    """Why *latest* must not be installed now, or None when it should be."""
    current = u.package_version()
    if update_check.version_tuple(latest) <= update_check.version_tuple(current):
        return f"{current} is up to date (newest release: {latest})"
    if update_check.is_skipped(latest):
        return f"{latest} is available but was skipped by the user"
    kind = update_kit.install_kind(update_check.DIST)[0]
    if kind not in ("uv", "pipx"):  # `update` would replace a checkout with the release
        return f"{latest} is available, but a {kind} install is never updated automatically"
    failed = state.get("failed") or {}
    if failed.get("version") == latest and 0 <= now - failed["at"] < _RETRY_FAILED_SEC:
        return f"{latest} failed to install earlier; next try within the hour"
    return None


def _run_update() -> int | None:
    """Run the update with its output in the log: its exit code, or None if it is
    still going at the limit. It is never killed: half an install is worse than a slow one."""
    with log_path().open("ab") as log:
        child = subprocess.Popen(
            _UPDATE_CMD,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # re-registering an OS job kills that job's process group
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    try:
        return child.wait(timeout=_INSTALL_LIMIT_SEC)
    except subprocess.TimeoutExpired:
        return None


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
    """
    pending = state["pending"]
    old, new = pending["from"], pending["version"].lstrip("v")
    installed = update_check.version_tuple(_installed_version()) or ()
    if installed >= update_check.version_tuple(new):
        del state["pending"]
        state.pop("failed", None)
        u.atomic_write_json(state_path(), state)
        _log(f"updated {old} → {new}" + (f", but setup exited {code}" if code else ""))
        outcome = "partial" if code else "updated"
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
    lang = i18n.current_language()
    fields = {
        "old": old, "new": new, "log": log_path(),
        "url": f"https://github.com/{update_check.REPO}/releases/tag/{pending['version']}",
    }
    aw.notify(
        i18n.t(f"notify.auto_update.{outcome}.title", lang, **fields),
        i18n.t(f"notify.auto_update.{outcome}.body", lang, **fields),
    )
    return True


def run_once(now: float | None = None) -> int:
    """One wake-up: at most one check, and at most one install."""
    now = time.time() if now is None else now
    if not aw.config_flag("auto_update", _config()):
        return 0
    state = aw._read_json(state_path())
    if state.get("pending") and not _settle(state, now):
        return 0
    if not _due(state, now):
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


def main(argv: Sequence[str] | None = None) -> int:
    """``run`` is the only command: it is what the scheduler invokes."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args != ["run"]:
        print("usage: python -m ai_accounts.auto_update run", file=sys.stderr)
        return 2
    u.extend_background_path()  # uv, pipx and git under a scheduler's minimal PATH
    os.environ[migrations.BACKGROUND_ENV] = "1"  # inherited by the update: see migrations._repair
    try:
        return run_once()
    except Exception:  # noqa: BLE001 - nobody reads a scheduled job's stderr
        _log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    os.environ["AI_ACCOUNTS_SCHEDULER_FOOTER"] = at._scheduler_footer(JOB)
    raise SystemExit(main())
