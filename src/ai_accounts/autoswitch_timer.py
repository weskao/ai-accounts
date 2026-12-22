"""OS scheduling for the auto-switch-on-low-quota feature.

This module owns ONLY the periodic-trigger plumbing — registering,
unregistering and reporting on an OS-level scheduled job, plus the entry
point that job invokes on each tick. The actual quota probe / profile switch
logic lives in :mod:`ai_accounts.autoswitch` (``run_autoswitch``) and the
provider wiring around it, both out of scope here.

Platform is selected via the module-level booleans in :mod:`ai_accounts._utils`
(``IS_MACOS`` / ``IS_LINUX`` / ``IS_WINDOWS``) — never ``sys.platform``
directly — so tests can force a platform without touching the real OS:

    macOS   - a launchd plist under ``~/Library/LaunchAgents/``, loaded via
              ``launchctl load``.
    Linux   - a systemd --user timer + service under
              ``~/.config/systemd/user/``, enabled via ``systemctl``; falls
              back to a tagged crontab entry when ``systemctl`` is absent.
    Windows - a scheduled task registered via ``schtasks /Create``.
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import _utils as u
from . import (
    ai_accounts,
    autoswitch_hooks,
    config_schema,
    host_identity,
    i18n,
    quota_reset,
    refresh_report,
)
from . import autoswitch as aw

LABEL = "com.ai_accounts.autoswitch"
# Auto-switch and reset detection run on every scheduled tick. Token refresh
# and voucher expiry checks keep their longer cadence.
_INTERVAL_FIELD = config_schema.field("timer_interval_min")
DEFAULT_INTERVAL_SEC = _INTERVAL_FIELD.default * 60
FULL_TICK_SEC = 30 * 60  # 30 minutes
# A scheduler fires a little early or late; a tick this close to the cadence
# counts as on time, so 6 x 5 min reliably yields a full tick every 30.
_TICK_SLACK_SEC = 60
CRON_TAG = "# ai-accounts-autoswitch"


@dataclass(frozen=True)
class Job:
    """One OS-scheduled job: ``python -m <module> run``, under its own names."""

    label: str
    module: str
    cron_tag: str
    summary: str


AUTOSWITCH = Job(LABEL, "ai_accounts.autoswitch_timer", CRON_TAG, "ai-accounts autoswitch")


def _run_command(job: Job = AUTOSWITCH) -> str:
    """The scheduled command line, quoted for a POSIX shell (cron, systemd).

    uv and pyenv interpreters live under paths like
    ``~/Library/Application Support/...``; unquoted, cron and systemd split the
    ExecStart at the space and the job silently never runs.
    """
    return f"{shlex.quote(sys.executable)} -m {job.module} run"


def _run_command_windows(job: Job = AUTOSWITCH) -> str:
    """Same command for ``schtasks /TR`` — cmd.exe wants double quotes, and
    POSIX single-quoting would be taken literally."""
    return f'"{sys.executable}" -m {job.module} run'


def _launchd_plist_path(job: Job = AUTOSWITCH) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{job.label}.plist"


def _systemd_unit_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def _systemd_timer_path(job: Job = AUTOSWITCH) -> Path:
    return _systemd_unit_dir() / f"{job.label}.timer"


def _systemd_service_path(job: Job = AUTOSWITCH) -> Path:
    return _systemd_unit_dir() / f"{job.label}.service"


def _cron_line(interval_sec: int, job: Job = AUTOSWITCH) -> str:
    """A crontab line running the check every *interval_sec*.

    cron's minute field only accepts a 0-59 step, so an interval longer than an
    hour is clamped to hourly rather than emitting an invalid ``*/120``.
    """
    minutes = min(59, max(1, interval_sec // 60))
    return f"*/{minutes} * * * * {_run_command(job)} {job.cron_tag}"


def _run_scheduler(cmd: Sequence[str], *, check: bool = False, **kwargs) -> None:
    """Run a command that changes the OS scheduler and repeat its errors on ``sys.stderr``.

    Never straight to the terminal: the config menu saves while its frame is on
    screen and collects ``sys.stderr``, which a child process would write past.
    """
    done = u.run(cmd, capture_output=True, errors="replace", **kwargs)
    if done.stderr and done.stderr.strip():
        u.log_yellow(done.stderr.strip())
    if check:
        done.check_returncode()


# ── install ───────────────────────────────────────────────────────────────

# shortcut: only the three folders macOS commonly gates; extend if another shows up.
_TCC_FOLDERS = ("Documents", "Desktop", "Downloads")


def _tcc_blocked_source() -> str | None:
    """The macOS-protected folder this package is loaded from, else None.

    launchd jobs get no access to ~/Documents, ~/Desktop or ~/Downloads, so an
    editable install living there makes every tick die on ``import ai_accounts``
    (exit 1, no output) — the scheduled autoswitch and refresh silently never run.
    """
    source = Path(__file__).resolve()
    home = Path.home().resolve()
    return next((name for name in _TCC_FOLDERS if source.is_relative_to(home / name)), None)


def _install_macos(interval_sec: int, job: Job = AUTOSWITCH) -> None:
    if blocked := _tcc_blocked_source():
        u.log_yellow(
            f"⚠️  ai-accounts is installed from ~/{blocked}, which macOS hides from launchd, "
            "so the timer will fail at start-up. Reinstall without --editable: "
            "uv tool install --reinstall <path-to-repo>"
        )
    plist_path = _launchd_plist_path(job)
    # Re-install must unload the stale job first: launchd keeps running the
    # already-loaded plist on its OLD StartInterval, so rewriting the file alone
    # makes "change the interval" silently do nothing.
    if plist_path.is_file():
        _run_scheduler(["launchctl", "unload", str(plist_path)])
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": job.label,
                "ProgramArguments": [
                    sys.executable,
                    "-m",
                    job.module,
                    "run",
                ],
                "StartInterval": interval_sec,
                "RunAtLoad": True,
            }
        )
    )
    _run_scheduler(["launchctl", "load", str(plist_path)], check=True)


def _install_linux_systemd(interval_sec: int, job: Job = AUTOSWITCH) -> None:
    unit_dir = _systemd_unit_dir()
    unit_dir.mkdir(parents=True, exist_ok=True)
    _systemd_service_path(job).write_text(
        f"[Unit]\nDescription={job.summary} check\n\n"
        f"[Service]\nType=oneshot\nExecStart={_run_command(job)}\n",
        encoding="utf-8",
    )
    _systemd_timer_path(job).write_text(
        f"[Unit]\nDescription={job.summary} timer\n\n"
        f"[Timer]\nOnUnitActiveSec={interval_sec}\nOnBootSec=60\n\n"
        "[Install]\nWantedBy=timers.target\n",
        encoding="utf-8",
    )
    # Reload before restarting: systemd caches unit contents, so a re-install
    # with a new interval is ignored until it re-reads them.
    _run_scheduler(["systemctl", "--user", "daemon-reload"], check=True)
    _run_scheduler(["systemctl", "--user", "enable", "--quiet", f"{job.label}.timer"], check=True)
    _run_scheduler(["systemctl", "--user", "restart", f"{job.label}.timer"], check=True)


def _install_linux_cron(interval_sec: int, job: Job = AUTOSWITCH) -> None:
    existing = u.run(["crontab", "-l"], capture_output=True)
    lines = [
        line for line in (existing.stdout or "").splitlines() if job.cron_tag not in line
    ]
    lines.append(_cron_line(interval_sec, job))
    # One tick at boot too, matching launchd's RunAtLoad and systemd's
    # OnBootSec — otherwise a reset that happened while the machine was off
    # waits for the next */N slot. Same tag, so uninstall drops both lines.
    lines.append(f"@reboot {_run_command(job)} {job.cron_tag}")
    _run_scheduler(["crontab", "-"], input="\n".join(lines) + "\n", check=True)


def _install_linux(interval_sec: int, job: Job = AUTOSWITCH) -> None:
    if u.have("systemctl"):
        _install_linux_systemd(interval_sec, job)
    else:
        _install_linux_cron(interval_sec, job)


def _install_windows(interval_sec: int, job: Job = AUTOSWITCH) -> None:
    minutes = max(1, interval_sec // 60)
    _run_scheduler(
        [
            "schtasks",
            "/Create",
            "/TN",
            job.label,
            "/TR",
            _run_command_windows(job),
            "/SC",
            "MINUTE",
            "/MO",
            str(minutes),
            "/F",
        ],
        check=True,
    )


def configured_interval_sec() -> int:
    """The `timer_interval_min` setting in seconds; the default if unreadable."""
    raw = aw.load_config().get(_INTERVAL_FIELD.key, _INTERVAL_FIELD.default)
    try:
        return _INTERVAL_FIELD.parse(str(raw)) * 60
    except ValueError:  # a hand-edited non-number
        return DEFAULT_INTERVAL_SEC


def install(interval_sec: int | None = None, job: Job = AUTOSWITCH) -> None:
    """Register *job* (default: the autoswitch check) with the OS scheduler.

    *interval_sec* defaults to the ``timer_interval_min`` setting.
    """
    if interval_sec is None:
        interval_sec = configured_interval_sec()
    if u.IS_MACOS:
        _install_macos(interval_sec, job)
    elif u.IS_LINUX:
        _install_linux(interval_sec, job)
    elif u.IS_WINDOWS:
        _install_windows(interval_sec, job)


# ── uninstall ─────────────────────────────────────────────────────────────

def _uninstall_macos(job: Job = AUTOSWITCH) -> None:
    plist_path = _launchd_plist_path(job)
    if plist_path.exists():
        _run_scheduler(["launchctl", "unload", str(plist_path)])
        plist_path.unlink()


def _uninstall_linux_cron(job: Job = AUTOSWITCH) -> None:
    existing = u.run(["crontab", "-l"], capture_output=True)
    lines = [
        line for line in (existing.stdout or "").splitlines() if job.cron_tag not in line
    ]
    _run_scheduler(["crontab", "-"], input="\n".join(lines) + ("\n" if lines else ""))


def _uninstall_linux(job: Job = AUTOSWITCH) -> None:
    timer_path = _systemd_timer_path(job)
    if timer_path.exists():
        _run_scheduler(["systemctl", "--user", "disable", "--quiet", "--now", f"{job.label}.timer"])
        timer_path.unlink()
        _systemd_service_path(job).unlink(missing_ok=True)
    else:
        _uninstall_linux_cron(job)


def _uninstall_windows(job: Job = AUTOSWITCH) -> None:
    _run_scheduler(["schtasks", "/Delete", "/TN", job.label, "/F"])


def uninstall(job: Job = AUTOSWITCH) -> None:
    """Remove *job* from the OS scheduler."""
    if u.IS_MACOS:
        _uninstall_macos(job)
    elif u.IS_LINUX:
        _uninstall_linux(job)
    elif u.IS_WINDOWS:
        _uninstall_windows(job)


# ── status ────────────────────────────────────────────────────────────────

def _status_linux(job: Job = AUTOSWITCH) -> str:
    if _systemd_timer_path(job).exists():
        return "installed"
    existing = u.run(["crontab", "-l"], capture_output=True)
    if job.cron_tag in (existing.stdout or ""):
        return "installed"
    return "not installed"


def _status_windows(job: Job = AUTOSWITCH) -> str:
    result = u.run(["schtasks", "/Query", "/TN", job.label], capture_output=True)
    return "installed" if result.returncode == 0 else "not installed"


def status(job: Job = AUTOSWITCH) -> str:
    """Report whether *job* is installed."""
    if u.IS_MACOS:
        return "installed" if _launchd_plist_path(job).exists() else "not installed"
    if u.IS_LINUX:
        return _status_linux(job)
    if u.IS_WINDOWS:
        return _status_windows(job)
    return "not installed"


# ── the scheduled job's entry point ─────────────────────────────────────────


def _run_provider(module: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", module, "autoswitch"], capture_output=True, text=True
    )


def _run_autoswitch_everywhere() -> None:
    """Default *check*: quota probe/switch across eligible providers in parallel.

    The provider registry lives with the hook installer, keeping timed and
    event-triggered checks on the same cross-platform support matrix. copilot,
    grok, devin and opencode have no Stop hook to install, so the timer is their
    only trigger.
    """
    modules = [autoswitch_hooks.module(provider) for provider in autoswitch_hooks.providers()]
    modules += [
        "ai_accounts.copilot_accounts",
        "ai_accounts.grok_accounts",
        "ai_accounts.devin_accounts",
        "ai_accounts.opencode_accounts",
    ]
    with ThreadPoolExecutor(max_workers=len(modules)) as pool:
        _ = list(pool.map(_run_provider, modules))


# A revoked refresh token is the only case any provider's refresh path logs
# with one of these exact phrases — see _is_revoked_error's call sites in
# codex_accounts.py, claude_accounts.py, gemini_accounts.py and
# grok_accounts.py: each logs "...Refresh token revoked..." / "...revoked/dead
# for..." inline, and codex/claude additionally print the bulk "❌ Revoked
# (re-login required): <names>" summary for a profile with no refresh_token to
# even attempt. A transient failure never matches either phrase — notably
# codex's own transient message reads "...refresh token may be expired OR
# revoked..." (codex_accounts.py:560), which does NOT contain either phrase
# below, so a 5xx/network hiccup can't false-trigger this. Matching full
# phrases instead of the bare word "revoked" also keeps a profile literally
# named e.g. "revoked-backup" from false-triggering off the printed table.
_REVOKED_MARKERS = ("token revoked", "revoked (re-login required)")

# ponytail: fixed per-provider ceiling, not a config knob — the CLI-proxy
# fallback (agy/grok, when a direct OAuth refresh can't run) spawns a vendor
# binary with no bound of its own, and macOS launchd won't start a new tick
# while one is still running, so one wedged subprocess would silently kill
# the timer forever. Upgrade path: make this configurable if a provider's CLI
# proxy routinely needs longer than this.
_REFRESH_TIMEOUT_SEC = 300


def _run_token_refresh_everywhere() -> str:
    """Default *refresh*: direct-OAuth token refresh, across every provider.

    Drives the same provider CLIs :func:`_run_autoswitch_everywhere` does
    (via :data:`ai_accounts.ai_accounts._TOOLS`, so the provider list is never
    duplicated), with ``refresh --all`` — already a ``<provider>-accounts
    refresh --all`` command on every one of them — in place of ``autoswitch``.

    Captured rather than run through :func:`ai_accounts.ai_accounts.cmd_forward`
    (which inherits stdio so its interactive commands — switch pickers, login
    flows — keep working): capturing here is what lets the caller tell a
    revoked refresh token apart from a routine, silent rotation. A hung
    provider is cut off after :data:`_REFRESH_TIMEOUT_SEC` rather than
    blocking the tick forever. Returns the combined stdout+stderr text — the
    exit code isn't surfaced, matching :func:`_run_autoswitch_everywhere`,
    whose analogous default ``check`` reports nothing back to ``run_once``
    either.
    """
    output_parts: list[str] = []
    for label, module in ai_accounts._TOOLS:
        ai_accounts._header(label)
        # The header goes into the captured text too (uncolored — the printed
        # one carries ANSI), so refresh_report can tell which provider a
        # failing profile belongs to. Without it the combined output is one
        # anonymous blob.
        output_parts.append(f"━━━ {label} ━━━")
        try:
            result = u.run(
                [sys.executable, "-m", module, "refresh", "--all"],
                capture_output=True,
                timeout=_REFRESH_TIMEOUT_SEC,
            )
            stdout, stderr = result.stdout, result.stderr
        except subprocess.TimeoutExpired as exc:
            stdout, stderr = exc.stdout or "", exc.stderr or ""
            u.log_red(f"❌ {label} refresh timed out after {_REFRESH_TIMEOUT_SEC}s")
        if stdout:
            print(stdout, end="")
            output_parts.append(stdout)
        if stderr:
            print(stderr, end="", file=sys.stderr)
            output_parts.append(stderr)
        print()
    return "\n".join(output_parts)


def run_once(
    check: Callable[[], None] | None = None,
    refresh: Callable[[], str] | None = None,
    collect: Callable[[], quota_reset.Snapshot] | None = None,
) -> int:
    """The scheduled job's entry point — invoked on every timer tick.

    Three INDEPENDENT gates, each reading its own config flag, run in this
    fixed order — ``enabled`` (quota auto-switch check), then
    ``token_refresh`` (renewing tokens across every provider), then
    ``reset_notify`` (quota-reset notifications, :func:`quota_reset.run_tick`)
    last. Any subset runs on a given tick: a user who does not want automatic
    account switching still wants live tokens (plan.md §4 phase 4 — this is
    the fix for `enabled=false` silently disabling refresh too), and either
    of those being off must not silently disable reset notifications either.
    The order is fixed, not stylistic: running ``reset_notify`` last means a
    bug in this newer, smaller feature can never delay or block the
    established switch/refresh behavior the other two gates already provide
    on every tick — a wedge or exception in `collect()` still lands after
    `check`/`refresh` have already completed.

    *check* / *refresh* / *collect* are the actual quota-probe/switch,
    token-refresh, and reset-notify-snapshot calls; when omitted *check* and
    *refresh* default to :func:`_run_autoswitch_everywhere` /
    :func:`_run_token_refresh_everywhere`, and *collect* defaults to
    :func:`quota_reset.run_tick`'s own default collector (a test may still
    inject its own to observe the call without driving real provider
    subprocesses).

    Auto-switch and reset detection run on every tick when enabled.
    Token refresh and voucher expiry checks run only on a full tick
    (at most every :data:`FULL_TICK_SEC`).

    A refresh tick alerts via :func:`ai_accounts.autoswitch.notify_once` only
    when the refresh output mentions a revoked refresh token — never for a
    routine, successful rotation.
    """
    now = int(time.time())
    full = _full_tick_due(now)
    if full:
        # Stamped before the work, so a crashing provider cannot turn every
        # 5-minute tick into a full one.
        _write_last_full_tick(now)
    if aw.config_flag("enabled"):  # fail closed: only a JSON `true` runs
        (check or _run_autoswitch_everywhere)()
    if full and aw.config_flag("token_refresh"):  # fail closed: same rule, own flag
        output = (refresh or _run_token_refresh_everywhere)()
        if any(marker in output.lower() for marker in _REVOKED_MARKERS):
            _report_revoked(output)
    # Every tick: an early reset (Codex/Claude handing quota back) moves no
    # deadline, so only asking the provider can see it.
    if (full and aw.config_flag("reset_expiry_notify")) or aw.config_flag("reset_notify"):
        quota_reset.run_tick(collect=collect, full=full)
    return 0


def _tick_state_path() -> Path:
    return aw.config_path().parent / "timer-state.json"


def _full_tick_due(now: int) -> bool:
    """True when the last full tick is FULL_TICK_SEC old, missing, or in the future."""
    try:
        last = json.loads(_tick_state_path().read_text(encoding="utf-8"))["last_full_tick"]
        elapsed = now - int(last)
    except (OSError, ValueError, KeyError, TypeError):
        return True
    # A negative age is a backward clock jump; don't stall until wall time catches up.
    return elapsed < 0 or elapsed >= FULL_TICK_SEC - _TICK_SLACK_SEC


def _write_last_full_tick(now: int) -> None:
    try:
        u.atomic_write_json(_tick_state_path(), {"last_full_tick": now})
    except OSError as exc:
        u.log_red(f"Could not record timer state: {exc}")


def _report_revoked(output: str) -> None:
    """Show and send the re-login report for one refresh tick's *output*.

    The terminal report is printed whether or not the notification goes out —
    a run inside its cooldown still has to say what it found — and the
    de-duplication key names the profiles, so a NEWLY revoked account alerts
    at once instead of hiding behind the previous alert's hour.

    Falls back to the generic one-liner when nothing could be attributed:
    ``_REVOKED_MARKERS`` matched, so an alert is owed even if the wording
    changed under the parser.
    """
    records = refresh_report.parse(output)
    if not records:
        aw.notify_once(
            "token-refresh:revoked",
            i18n.t("notify.revoked.title"),
            i18n.t("notify.revoked.body"),
        )
        return
    refresh_report.print_report(records)
    key = ",".join(sorted(f"{r.provider}/{r.profile}" for r in records))
    aw.notify_once(
        f"token-refresh:revoked:{key}",
        refresh_report.title(records),
        refresh_report.message(records),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI dispatch — this is the command line the scheduled job runs.

    ``install`` / ``uninstall`` / ``status`` manage the OS scheduling;
    ``run`` is what the scheduler itself invokes on each tick.
    """
    args = sys.argv[1:] if argv is None else list(argv)
    cmd = args[0] if args else "status"
    if cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "status":
        print(status())
    elif cmd == "run":
        from . import migrations

        u.extend_background_path()
        os.environ[migrations.BACKGROUND_ENV] = "1"  # inherited by the provider children
        with u.file_lock(aw.update_lock_path(), timeout=0) as free:
            if not free:  # an auto-update is replacing this very venv; the next tick catches up
                return 0
            migrations.first_run(["run"])
            return run_once()
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    return 0


def job_main(
    job: Job, argv: Sequence[str] | None, commands: dict[str, Callable[[], int]], log: Callable[[str], None]
) -> int:
    """Entry point of an update job: one of *commands*, set up for a scheduler's bare environment."""
    from . import migrations

    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 1 or args[0] not in commands:
        print(f"usage: python -m {job.module} {'|'.join(commands)}", file=sys.stderr)
        return 2
    u.extend_background_path()  # uv, pipx, brew and git under a minimal PATH
    os.environ[migrations.BACKGROUND_ENV] = "1"  # inherited by the update: see migrations._repair
    try:
        return commands[args[0]]()
    except Exception:  # noqa: BLE001 - nobody reads a scheduled job's stderr
        log(traceback.format_exc())
        return 1


def update_line(
    outcome: str, name: str, old: str, *, manager: str = "", new: str = "", command: str = ""
) -> str:
    """What happened to one program, ``updated`` or ``failed``; *manager* is the brew/uv/pipx behind it."""
    via = i18n.t("notify.update.via", manager=manager) if manager else ""
    return i18n.t(f"notify.update.{outcome}.line", name=name, old=old or "?", new=new, via=via, command=command)


def announce_update(outcome: str, *blocks: str, log: Path | None = None) -> None:
    """The one layout of every update message: a title, then *blocks* with a blank line between them."""
    parts = [block for block in blocks if block]
    if log:
        parts.append(i18n.t("notify.update.log", log=str(log).replace(str(Path.home()), "~", 1)))
    aw.notify(i18n.t(f"notify.update.{outcome}.title"), "\n\n".join(parts))


def _scheduler_footer(job: Job = AUTOSWITCH) -> str:
    if u.IS_MACOS:
        return host_identity.launchd_footer(job.label)
    if u.IS_WINDOWS:
        return host_identity.scheduler_footer("Task Scheduler", job.label)
    if u.IS_LINUX and _systemd_timer_path(job).exists():
        return host_identity.scheduler_footer("systemd", f"{job.label}.timer")
    if u.IS_LINUX:
        return host_identity.scheduler_footer("cron", job.cron_tag.removeprefix("# "))
    return ""


if __name__ == "__main__":
    if sys.argv[1:] == ["run"]:
        os.environ["AI_ACCOUNTS_SCHEDULER_FOOTER"] = _scheduler_footer()
    raise SystemExit(main())
