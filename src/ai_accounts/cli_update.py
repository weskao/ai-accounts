"""Unattended updates of the AI CLIs themselves (codex, claude, …), run by an OS job of its own.

The job exists while the ``cli_update`` setting is on (:func:`sync`). Like
:mod:`ai_accounts.auto_update` it wakes at least every 15 minutes and decides from
the time of the last run whether one is due, so time spent powered off is caught
up with one run and a boot without network is retried soon.

A CLI is updated by whatever installed it: a Homebrew, uv or pipx install by that
manager, any other one by its own update command (``Provider.update``). They run
one after another, also while a session of that CLI is open, and hold
:func:`ai_accounts.autoswitch.update_lock_path` so no timer tick restarts a CLI
that is being replaced.

State: ``cli-update-state.json`` beside the config (``checked_at``, the shell's
``path``, and per CLI in ``clis`` its last ``version`` and whether it ``failed``).
Log: ``cli-update.log``.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

from . import _utils as u
from . import autoswitch as aw
from . import autoswitch_timer as at
from . import config_schema, i18n, migrations
from .providers import PROVIDERS, Provider

JOB = at.Job(
    "com.ai_accounts.cliupdate", "ai_accounts.cli_update", "# ai-accounts-cliupdate", "ai-accounts AI CLI updates"
)
_LOCK_WAIT_SEC = 10 * 60  # a timer tick refreshing every provider's token can take minutes
_UPDATE_LIMIT_SEC = 15 * 60
_VERSION_LIMIT_SEC = 30
_PROBE_URL = "https://github.com"

# Where a package manager keeps what it installed → the command that updates it.
_MANAGERS = (
    (re.compile(r"/Caskroom/([^/]+)/"), ("brew", "upgrade", "--cask")),
    (re.compile(r"/Cellar/([^/]+)/"), ("brew", "upgrade")),
    (re.compile(r"/uv/tools/([^/]+)/"), ("uv", "tool", "upgrade")),
    (re.compile(r"/pipx/venvs/([^/]+)/"), ("pipx", "upgrade")),
)
# Managers a CLI's own update command drives by itself; they are only named in messages.
_NODE_MANAGERS = (
    (re.compile(r"/\.bun/install/global/node_modules/"), "bun"),
    (re.compile(r"/lib/node_modules/|/npm/[^/]+\.cmd$", re.IGNORECASE), "npm"),
)


def state_path() -> Path:
    return aw.config_path().with_name("cli-update-state.json")


def log_path() -> Path:
    return aw.config_path().with_name("cli-update.log")


def _log(text: str) -> None:
    u.append_log(log_path(), text)


def _interval_sec() -> int:
    return config_schema.interval_sec("cli_update_interval", aw.stored_config())


def tick_sec() -> int:
    """How often the OS wakes the job; whether a run is due is decided on waking."""
    return min(_interval_sec(), u.MAX_TICK_SEC)


def sync() -> None:
    """Make the OS job match the settings: registered while on, gone while off.

    A job that is new here starts its clock now, so nothing is updated until one
    interval later: the setting is on by default and can still be turned off.
    """
    present = at.status(JOB) == "installed"
    if not aw.config_flag("cli_update", aw.stored_config()):
        if present:
            at.uninstall(JOB)
        return
    state = aw._read_json(state_path())
    if not present:
        state["checked_at"] = time.time()
    if not os.environ.get(migrations.BACKGROUND_ENV):
        state["path"] = os.environ.get("PATH", "")  # npm/nvm installs are only on the user's own PATH
    u.atomic_write_json(state_path(), state)
    at.install(tick_sec(), JOB)


def _installed_at(binary: str) -> str:
    """Where the CLI at *binary* really is: through links, and through a shell script that wraps it.

    What a script starts cannot be read from it, so a copy further down PATH counts
    only if a package manager owns it and it reports the script's own version. That
    keeps a pnpm or asdf shim, also a script, apart from an unrelated copy.
    """
    path = Path(binary).resolve()
    installed_at = path.as_posix()
    if any(location.search(installed_at) for location, _ in (*_MANAGERS, *_NODE_MANAGERS)):
        return installed_at
    try:
        with path.open("rb") as file:
            is_script = re.match(rb"#!.*sh\b", file.readline(200))
    except OSError:
        return installed_at
    if not is_script:
        return installed_at
    copies = (shutil.which(Path(binary).name, path=folder) for folder in os.get_exec_path())
    owned = {
        real: copy for copy in copies
        if copy and any(location.search(real := Path(copy).resolve().as_posix()) for location, _ in _MANAGERS)
    }
    version = _version(binary) if owned else ""
    return next((real for real, copy in owned.items() if version and _version(copy) == version), installed_at)


def update_command(provider: Provider, binary: str) -> list[str] | None:
    """The command that updates the CLI at *binary*, or None if only the user can do it."""
    installed_at = _installed_at(binary)
    for location, command in _MANAGERS:
        if found := location.search(installed_at):
            return [*command, found[1]]
    return [binary, *provider.update] if provider.update else None


def installed_by(binary: str) -> str:
    """The package manager that installed the CLI at *binary*, or "" when its location does not tell."""
    installed_at = _installed_at(binary)
    managers = (*((location, command[0]) for location, command in _MANAGERS), *_NODE_MANAGERS)
    return next((name for location, name in managers if location.search(installed_at)), "")


def note(key: str, lang: str | None = None) -> str:
    """What the settings page says beside the switch of provider *key*."""
    provider = next(p for p in PROVIDERS if p.key == key)
    binary = shutil.which(provider.binary)
    if binary is None:
        return i18n.t("cli_update.note.missing", lang)
    if not provider.update and update_command(provider, binary) is None:
        return i18n.t("cli_update.note.manual", lang)
    last = (aw._read_json(state_path()).get("clis") or {}).get(key) or {}
    return i18n.t("cli_update.note.failed", lang) if last.get("failed") else str(last.get("version") or "")


def _version(binary: str) -> str:
    """What ``<binary> --version`` reports, or "" when it does not start."""
    try:
        done = u.run(
            [binary, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_VERSION_LIMIT_SEC, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    found = re.search(r"\d+(?:\.\d+)+(?:[-+][\w.+-]*\w)?", done.stdout or "")
    return found[0] if found and done.returncode == 0 else ""


def _online() -> bool:
    try:
        urllib.request.urlopen(urllib.request.Request(_PROBE_URL, method="HEAD"), timeout=10).close()
    except urllib.error.HTTPError:
        return True  # it answered
    except OSError:
        return False
    return True


def _update_one(provider: Provider, binary: str, command: Sequence[str]) -> tuple[str, str, bool] | None:
    """Update one CLI: its version before and after, and whether that worked. None = nothing there to update."""
    before = _version(binary)
    if not before and command[0] == binary:  # a leftover launcher: it cannot update itself either
        _log(f"{provider.binary}: does not start, skipped")
        return None
    _log(f"{provider.binary}: {before or 'unknown version'}, running: {' '.join(command)}")
    try:
        code = u.run_logged(command, log_path(), timeout=_UPDATE_LIMIT_SEC, env={"HOMEBREW_NO_ASK": "1"})
    except OSError as exc:
        _log(f"{provider.binary}: {exc}")
        return before, before, False
    after = _version(shutil.which(provider.binary) or binary)
    if after and after != before:
        _log(f"{provider.binary}: {before} → {after}")
        return before, after, True
    if after and code == 0:
        _log(f"{provider.binary}: {after} is up to date")
        return before, after, True
    reason = "still running after the time limit" if code is None else f"exit {code}"
    _log(f"{provider.binary}: update failed ({reason}{'' if after else ', and it no longer starts'})")
    return before, after, False


def _update_all(state: dict, targets: list[Provider]) -> None:
    """Update every CLI in *targets*, saving each result as it lands, then send one message.

    As in ``ai-accounts list``, each provider is on its own: one that is missing or
    goes wrong never costs the others their turn.
    """
    updated: list[str] = []
    failed: list[str] = []
    seen = state.setdefault("clis", {})
    for provider in targets:
        binary = shutil.which(provider.binary)
        if binary is None:  # uninstalled while this run waited for the lock
            continue
        command = update_command(provider, binary)
        if command is None:
            _log(f"{provider.binary}: cannot be updated without you; run its own update command")
            continue
        last = seen.get(provider.key) or {}
        try:
            result = _update_one(provider, binary, command)
        except Exception as exc:  # noqa: BLE001 - reported like any failed update
            _log(f"{provider.binary}: update failed ({type(exc).__name__}: {exc})")
            result = (str(last.get("version") or ""), "", False)
        if result is None:
            continue
        before, after, worked = result
        repeated = last.get("failed")
        seen[provider.key] = {"version": after or before, "failed": not worked}
        u.atomic_write_json(state_path(), state)
        if worked and after == before:
            continue
        manager = installed_by(shutil.which(provider.binary) or binary)
        if worked:
            updated.append(at.update_line("updated", provider.name, before, manager=manager, new=after))
        elif not repeated:  # said once per failing streak, not every day
            by_hand = " ".join([Path(command[0]).name, *command[1:]])
            failed.append(at.update_line("failed", provider.name, before, manager=manager, command=by_hand))
    if updated or failed:
        outcome = "mixed" if updated and failed else "updated" if updated else "failed"
        at.announce_update(outcome, "\n".join(updated), "\n".join(failed), log=log_path() if failed else None)


def run_once(now: float | None = None) -> int:
    """One wake-up: at most one round of updates."""
    now = time.time() if now is None else now
    cfg = aw.stored_config()
    if not aw.config_flag("cli_update", cfg):
        return 0
    state = aw._read_json(state_path())
    if not u.check_due(state.get("checked_at"), now, _interval_sec(), tick_sec()):
        return 0
    targets = [p for p in PROVIDERS if aw.config_flag(f"cli_update_{p.key}", cfg) and u.have(p.binary)]
    if targets and not _online():
        _log("no network; trying again on the next run")
        return 0
    with u.file_lock(aw.update_lock_path(), timeout=_LOCK_WAIT_SEC) as free:
        if not free:
            _log("ai-accounts is busy; trying again on the next run")
            return 0
        if aw._read_json(state_path()).get("checked_at") != state.get("checked_at"):
            return 0  # cron starts a run per minute regardless: another one did the work while this one waited
        state["checked_at"] = now  # before the work: a power cut must not start it all over again
        u.atomic_write_json(state_path(), state)
        _update_all(state, targets)
    return 0


def _trusted_folder(folder: str) -> bool:
    """Whether the job may run programs from this entry of the saved PATH: not one
    that depends on the working directory, belongs to a project, or anyone can write."""
    # shortcut: owners and parent folders are not checked, so this trusts what the user's
    # own shell already runs; check them if the PATH ever comes from anywhere else.
    path = Path(folder)
    if not path.is_absolute() or "node_modules" in path.parts or (path.parent / "pyvenv.cfg").is_file():
        return False
    try:
        mode = path.stat().st_mode
    except OSError:
        return False
    return u.IS_WINDOWS or not mode & stat.S_IWOTH  # Windows reports every folder as writable


def _run() -> int:
    # First, so that with two copies of a CLI the one the user runs is updated.
    if path := aw._read_json(state_path()).get("path"):
        saved = filter(_trusted_folder, str(path).split(os.pathsep))
        os.environ["PATH"] = os.pathsep.join(dict.fromkeys([*saved, *os.get_exec_path()]))
    return run_once()


def main(argv: Sequence[str] | None = None) -> int:
    """``run`` is the only command: it is what the scheduler invokes."""
    return at.job_main(JOB, argv, {"run": _run}, _log)


if __name__ == "__main__":
    os.environ["AI_ACCOUNTS_SCHEDULER_FOOTER"] = at._scheduler_footer(JOB)
    raise SystemExit(main())
