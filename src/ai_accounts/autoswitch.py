"""Shared foundation for auto-switch-on-low-quota.

Holds the on-disk configuration (``~/.ai-accounts/config.json``) and the
notification funnel used when a switch happens — or can't. Selection and
trigger logic lives elsewhere; this module only stores settings and speaks to
the user.

The key list itself is declared once, in :mod:`ai_accounts.config_schema` (type,
default, allowed values, masked-ness, label); ``DEFAULTS`` and
``NOTIFY_CHANNELS`` below are derived from it, so a new setting is added there
and nothing here changes. Import direction is one-way: ``config_schema`` is a
leaf and must never import this module.

``switch_when_used_pct`` is a **USED** percentage, matching
``usage_format.UsageWindow.percentage`` (0-100 used), and the trigger fires
when ``used_pct >= switch_when_used_pct``:

switch_when_used_pct = 90 means: switch once 90% of the quota is USED, i.e. when 10% remains.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import telegram_kit

from . import _utils as u
from . import config_schema, i18n, secrets_store
from .providers import PROVIDERS
from .usage_format import UsageWindow

CONFIG_ENV = "AI_ACCOUNTS_CONFIG_JSON"

NOTIFY_CHANNELS = config_schema.NOTIFY_CHANNELS

# The card every "account switched" notice carries on the telegram channel.
# Bundled in the wheel under assets/.
SWITCH_IMAGE = Path(__file__).parent / "assets" / "account_switch.jpeg"

DEFAULTS: dict[str, object] = config_schema.defaults()


def config_path() -> Path:
    """Path to the ai-accounts config file (``$AI_ACCOUNTS_CONFIG_JSON`` wins)."""
    override = os.environ.get(CONFIG_ENV)
    return Path(override) if override else Path.home() / ".ai-accounts" / "config.json"


def _read_json(path: Path) -> dict:
    """*path* parsed as a JSON object — ``{}`` when absent, unreadable or junk."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_private(path: Path, text: str) -> None:
    """Write *text* to *path* owner-only and atomically.

    Created 0600 up front rather than chmod'ed afterwards, so a stored secret
    is never briefly readable by other local users, and swapped in with
    ``os.replace`` so a crash mid-write cannot truncate the previous contents.
    Raises ``OSError`` if the write fails.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            tmp = Path(handle.name)
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise


def _secret_keys() -> tuple[str, ...]:
    """Which settings are secrets, read off the schema rather than named here.

    A newly masked field in ``config_schema.FIELDS`` must start being kept out
    of the config file automatically; a hand-maintained list here would drift.
    """
    return tuple(field.key for field in config_schema.FIELDS if field.masked)


def _no_store_message(key: str) -> str:
    """Why a secret could not be saved, and the one thing the user can do instead."""
    reason = secrets_store.unavailable_reason()
    return i18n.t(
        "error.no_credential_store",
        default=(
            "{key} was not saved: this machine has no credential store"
            "{reason} and a secret is never written to the config file. "
            "Export {env} instead."
        ),
        key=key,
        reason=f" ({reason})" if reason else "",
        env=secrets_store.env_var(key),
    )


def stored_config() -> dict:
    """The config file over the defaults, without secrets: :func:`load_config` also
    reads the keychain, which a job waking every few minutes should not."""
    return {**DEFAULTS, **_read_json(config_path())}


def load_config() -> dict:
    """Stored settings layered over :data:`DEFAULTS` (unknown keys included).

    Secrets come from the credential store (or the environment) and are laid
    over whatever the file holds, so a legacy plaintext token keeps working
    until the next :func:`save_config` migrates it out.
    """
    cfg = stored_config()
    for key in _secret_keys():
        stored = secrets_store.get(key)
        if stored:
            cfg[key] = stored
    return cfg


def config_flag(key: str, cfg: dict | None = None) -> bool:
    """One boolean setting, failing CLOSED on anything that isn't JSON ``true``.

    ``bool()`` is wrong for every switch in this config: a hand-edited
    ``"enabled": "false"`` is valid JSON and a truthy string, so a bare
    truthiness check runs the feature while the user believes it is off. Only
    a real ``true`` counts — every other shape (a string, a number, junk)
    reads as off. Pass *cfg* to reuse a config the caller already loaded.
    """
    return (load_config() if cfg is None else cfg).get(key) is True


def save_config(updates: dict) -> dict:
    """Merge *updates* into the stored config and rewrite it owner-only.

    Keys already in the file that this module knows nothing about are kept —
    a newer ai-accounts's settings must survive an older one's write. Raises
    ``ValueError`` (before touching the file) on an unknown notify channel, or
    when a secret was given but no credential store can hold it.

    Secrets never reach the JSON: they are routed to the OS credential store
    and dropped from the payload. A legacy plaintext token found in the file
    is migrated the same way, so the first save after upgrading is what gets
    it off disk. The returned dict still carries the secret — callers use it
    as the effective config, and it is never printed unmasked.
    """
    stored = {**_read_json(config_path()), **updates}
    channel = stored.get("notify", DEFAULTS["notify"])
    if channel not in NOTIFY_CHANNELS:
        raise ValueError(
            i18n.t(
                "error.notify_channel",
                default="invalid notify channel {channel}: expected one of {channels}",
                channel=repr(channel),
                channels=", ".join(NOTIFY_CHANNELS),
            )
        )
    payload = dict(stored)
    for key in _secret_keys():
        if key not in payload:
            continue
        value = str(payload[key] or "")
        if not secrets_store.available():
            # Refuse a NEW secret rather than write it plaintext. A legacy one
            # already in the file is left exactly where it is: popping it here
            # would destroy the only copy the user has.
            if key in updates and value:
                raise ValueError(_no_store_message(key))
            continue
        if not secrets_store.set(key, value) and value:
            raise ValueError(_no_store_message(key))
        payload.pop(key)
    _write_private(config_path(), json.dumps(payload, indent=2) + "\n")
    i18n.refresh()  # `language` may have just changed — drop the cached answer
    return stored


# Masking lives in config_schema (the schema needs it to render a masked field);
# kept under the historical private name for this module's callers.
_mask = config_schema.mask_secret


def masked_config() -> dict:
    """:func:`load_config` with every secret masked — safe to print or log.

    Which keys are secret is read off the schema, not named here: a masked key
    added to ``config_schema.FIELDS`` must not leak on the way out just
    because this function was never updated.
    """
    cfg = load_config()
    for field in config_schema.FIELDS:
        if field.masked:
            cfg[field.key] = _mask(str(cfg.get(field.key, "")))
    return cfg


def _telegram_notify(title: str, message: str, cfg: dict, image: Path | None = None) -> bool:
    """Send *title*/*message* over the Bot API. False on missing credentials or any failure.

    With *image* the text is the photo's caption; an unreadable or rejected photo
    falls back to the plain text, so the notice itself is never lost."""
    token = str(cfg.get("telegram_bot_token", ""))
    chat_id = str(cfg.get("telegram_chat_id", ""))
    if not token or not chat_id:
        u.log_red("Telegram notifications need telegram_bot_token and telegram_chat_id")
        return False
    text = "\n".join(part for part in (title, message) if part)
    footer = os.environ.get("AI_ACCOUNTS_SCHEDULER_FOOTER")
    if not footer and (label := os.environ.get("AI_ACCOUNTS_LAUNCHD_LABEL")):
        footer = f"\nlaunchd: {label}"
    text += footer or ""
    return bool(image and telegram_kit.send_photo(token, chat_id, image, text)) or telegram_kit.send_message(
        token, chat_id, text
    )


def notify(title: str, message: str, image: Path | None = None) -> bool:
    """Send *title*/*message* over the configured channel.

    *image* is only used by the ``telegram`` channel (as a captioned photo);
    ``desktop`` notifications stay text-only.

    Every outgoing notification carries the device label as its last line —
    appended here, the one funnel all callers route through, so a new call
    site cannot forget it. ``source_device()`` shells out (scutil), so it is
    only consulted once a real channel is known: an unattended poll with
    notifications off never spawns a subprocess.

    Returns True when the message went out. A missing notifier, bad
    credentials or a dead network is reported as False — notification is
    never allowed to take down its caller.
    """
    cfg = load_config()
    channel = cfg.get("notify")
    if channel in ("desktop", "telegram"):
        message = "\n".join(part for part in (message, u.source_device()) if part)
    if channel == "desktop":
        return u.desktop_notify(title, message)
    if channel == "telegram":
        return _telegram_notify(title, message, cfg, image)
    if channel != "none":
        u.log_red(f"Unknown notify channel {channel!r} in {config_path()} — nothing sent")
    return False


# ── one-shot notifications ───────────────────────────────────────────────────
# "No account to switch to" is true on every poll until the quota resets, so
# the raw notify() would repeat it every minute. State is a {state_key: sent_at}
# map beside the config: a key inside its cooldown stays silent, an unseen key
# (other provider, candidate reappeared) speaks up immediately. Keyed rather
# than a single slot because ai-accounts drives eight providers together — two
# can be out of candidates at once, and one must not evict the other.

def state_path() -> Path:
    """Path to the de-duplication state, beside the config file."""
    return config_path().with_name("autoswitch-state.json")


def update_lock_path() -> Path:
    """Held by every timer tick and by an auto-update, so neither runs under the other."""
    return config_path().with_name("update.lock")


def notify_once(
    state_key: str, title: str, message: str, *, cooldown: float = 3600
) -> bool:
    """:func:`notify`, unless *state_key* was already reported recently.

    Returns True when the message was actually sent. Re-arms when *state_key*
    changes (a candidate reappeared, another provider ran dry) or once
    *cooldown* seconds have passed.
    """
    now = time.time()
    seen = _read_json(state_path())
    last = seen.get(state_key)
    # A key that was never recorded — or recorded as junk — is not suppressed,
    # and neither is a negative age: a backward clock jump (NTP, VM resume)
    # must not mute the notification until wall-clock catches up.
    if isinstance(last, (int, float)) and 0 <= now - last < cooldown:
        return False
    if not notify(title, message):
        return False  # nothing was shown, so nothing to de-duplicate against
    # Expired entries can never suppress anything again, so drop them (junk
    # values included) and the file stays the size of the live state.
    # ponytail: prunes with the caller's cooldown; fine while callers share one.
    fresh = {
        k: v
        for k, v in seen.items()
        if isinstance(v, (int, float)) and 0 <= now - v < cooldown
    }
    fresh[state_key] = now
    try:
        _write_private(state_path(), json.dumps(fresh))
    except OSError as exc:
        # The user has already been told; losing the marker only risks a repeat.
        u.log_red(f"Could not record notification state: {exc}")
    return True


# ── the engine ───────────────────────────────────────────────────────────────


SWITCH_REASONS = (
    "disabled",         # auto-switching is off in the config
    "no_active",        # the provider has no active profile to switch away from
    "unknown",          # the active profile's usage could not be determined
    "below_threshold",  # still has quota — nothing to do
    "no_candidate",     # out of quota, but every alternative is too
    "switched",         # moved to another profile
    "switch_failed",    # a target was chosen but the switch callable refused
)


@dataclass(frozen=True, slots=True)
class SwitchOutcome:
    """What one auto-switch attempt did.

    ``to_profile`` is set only when ``switched`` is True; on a failed switch the
    profile that was attempted is named in ``error`` instead.
    """

    provider: str
    switched: bool
    reason: str
    from_profile: str | None = None
    to_profile: str | None = None
    used_pct: int | None = None
    error: str | None = None
    restarted: bool | None = None


def _used_pct(probe: Callable[[str], UsageWindow | None], name: str) -> int | None:
    """``probe(name)``'s used percentage, or None when it cannot be determined."""
    try:
        window = probe(name)
    except Exception as exc:
        u.log_red(f"usage lookup for {name} failed: {exc}")
        return None
    return None if window is None else window.percentage


def pick_window(
    hourly: UsageWindow | None,
    weekly: UsageWindow | None,
    cfg: dict | None = None,
) -> UsageWindow | None:
    """The window the trigger reads, per the ``switch_window`` setting.

    Single-window choices use only the selected window, with weekly as the
    default. ``"either"`` reads the highest usage among available windows so
    the same threshold can trigger on either window and screen candidates.
    Pass *cfg* to reuse a config the caller already loaded.
    """
    chosen = (load_config() if cfg is None else cfg).get("switch_window")
    if chosen == "either":
        windows = (window for window in (weekly, hourly) if window is not None)
        return max(windows, key=lambda window: window.percentage, default=None)
    return hourly if chosen == "5h" else weekly


def _restarted(restart: Callable[[], bool]) -> bool:
    """Run the caller's restart hook; a hook that fails is False, never a raise."""
    try:
        return bool(restart())
    except Exception as exc:
        u.log_red(f"restart after switch failed: {exc}")
        return False


def run_autoswitch(
    provider: str,
    profiles: list[str],
    active: str | None,
    probe: Callable[[str], UsageWindow | None],
    switch: Callable[[str], bool],
    restart: Callable[[], bool] | None = None,
) -> SwitchOutcome:
    """Move *provider* off *active* when it is out of quota.

    Provider-agnostic: callers pass plain functions and data. *probe* returns a
    profile's usage window, or None when it cannot be determined; *switch*
    activates a profile and returns whether that worked; *restart* — when given
    — runs once after a successful switch (what it does is the caller's call).

    Fires when the active profile's used percentage reaches
    ``switch_when_used_pct``. The target is the candidate with the lowest used
    percentage *strictly below* that threshold, ties broken by profile name;
    the active profile and any candidate without usage data are skipped. A
    candidate whose *switch* fails hands over to the next one in that order,
    so one dead profile cannot wedge the run. A dead end goes through
    :func:`notify_once`, a switch through :func:`notify`.
    Never raises: probe, switch and restart failures come back inside the
    returned :class:`SwitchOutcome`.
    """
    used: int | None = None

    def outcome(
        reason: str,
        *,
        to_profile: str | None = None,
        error: str | None = None,
        restarted: bool | None = None,
    ) -> SwitchOutcome:
        return SwitchOutcome(
            provider=provider,
            switched=reason == "switched",
            reason=reason,
            from_profile=active,
            to_profile=to_profile,
            used_pct=used,
            error=error,
            restarted=restarted,
        )

    cfg = load_config()
    if not config_flag("enabled", cfg):
        return outcome("disabled")
    if active is None:
        return outcome("no_active")
    try:
        threshold = int(cfg["switch_when_used_pct"])
    except (TypeError, ValueError):
        threshold = int(DEFAULTS["switch_when_used_pct"])
    used = _used_pct(probe, active)
    if used is None:
        return outcome("unknown")
    if used < threshold:
        return outcome("below_threshold")
    qualified: list[tuple[int, str]] = []
    for name in profiles:
        if name == active:
            continue
        candidate = _used_pct(probe, name)
        if candidate is not None and candidate < threshold:
            qualified.append((candidate, name))
    if not qualified:
        notify_once(
            f"{provider}:no-candidate",
            i18n.t(
                "notify.no_candidate.title",
                provider=provider,
                profile=active,
                used=used,
            ),
            i18n.t("notify.no_candidate.body", threshold=threshold),
        )
        return outcome("no_candidate")
    # Least used first, ties by name — then on to the next one when a switch
    # fails. A single unactivatable profile (a foreign credential blob, a
    # revoked token) would otherwise be re-picked and re-fail on every later
    # tick, wedging the switch on a dead target with live accounts waiting
    # behind it. Reported as switch_failed only once every candidate refused.
    target: str | None = None
    target_used = 0
    error: str | None = None
    for candidate_used, candidate in sorted(qualified):
        failure = f"{provider}: could not switch to {candidate}"
        try:
            switched = switch(candidate)
        except Exception as exc:
            switched, failure = False, f"{failure}: {exc}"
        if switched:
            target, target_used = candidate, candidate_used
            break
        u.log_red(failure)
        error = failure
    if target is None:
        return outcome("switch_failed", error=error)
    # Restart first, notify second: the notification states whether the new
    # account is already live or the user still has to restart, and it can
    # only know that after the restart has been attempted.
    restarted = None if restart is None else _restarted(restart)
    body = i18n.t("notify.switched.restarted" if restarted else "notify.switched.restart_needed")
    notify(
        i18n.t(
            "notify.switched.title",
            provider=provider,
            from_profile=active,
            to_profile=target,
            used=used,
            to_used=target_used,
        ),
        body,
        image=SWITCH_IMAGE,
    )
    return outcome("switched", to_profile=target, restarted=restarted)


# ── post-switch restart ladder ───────────────────────────────────────────────
# "Seamless switch, else auto-restart, else prompt the user" (the requirement
# this implements). See docs/autoswitch-hot-reload-spike.md — its probes found
# NO provider hot-reloads credentials today, so "seamless" is unreachable for
# every provider; it stays in the vocabulary for the day one gains it.

RUNGS = ("seamless", "auto-restart", "manual-restart")

# Plain data, not a config key — see docs/autoswitch-hot-reload-spike.md
# "Summary" table. The quota-backed providers ship auto-restart today (none reached seamless);
# claude's exclusion of its own session and agy's IDE-running downgrade are
# the two conditions from that table's footnotes ¹ ² — the exclusion is the
# caller's job (it owns the injected ``resume`` callable), the IDE downgrade
# is applied here by effective_rung().
#
# grok reaches its rung through the CLI billing proxy's weekly window
# (grok_usage.py) and resumes with `grok --continue`.
PROVIDER_VERDICTS: dict[str, str] = {p.key: p.verdict for p in PROVIDERS if p.verdict is not None}


def effective_rung(
    provider: str,
    *,
    interactive: bool = False,
    agy_ide_running: bool = False,
    verdicts: dict[str, str] = PROVIDER_VERDICTS,
) -> str:
    """The rung actually in play for one switch of *provider*.

    Starts from *verdicts* (default :data:`PROVIDER_VERDICTS`); a missing or
    unrecognized entry defaults to ``"manual-restart"`` — the safe rung when a
    provider's verdict is not known. agy is forced to ``"manual-restart"``
    whenever *agy_ide_running* is True, regardless of its table entry — the
    Antigravity IDE rewrites the keyring instantly and has no programmatic
    resume (docs/autoswitch-hot-reload-spike.md, agy section, footnote ²).
    An auto-restart verdict is also downgraded whenever *interactive* is
    False — SAFETY: a background timer poll has no TTY to restart into, and
    must never spawn or restart anything unattended.
    """
    rung = verdicts.get(provider, "manual-restart")
    if rung not in RUNGS:
        rung = "manual-restart"
    if provider == "agy" and agy_ide_running:
        rung = "manual-restart"
    if rung == "auto-restart" and not interactive:
        rung = "manual-restart"
    return rung


def build_restart(
    provider: str,
    resume: Callable[[], bool],
    *,
    interactive: bool = False,
    agy_ide_running: bool = False,
    verdicts: dict[str, str] = PROVIDER_VERDICTS,
) -> Callable[[], bool] | None:
    """The zero-arg ``restart`` hook to pass into :func:`run_autoswitch`, or None.

    *resume* is the caller's own "spawn the resume command" (e.g. ``codex
    resume --last``, ``claude --continue`` excluding its own session — that
    exclusion is the caller's job, since only it knows how to identify
    itself). This factory only decides *whether* resume ever runs, from
    :func:`effective_rung`: seamless never calls it (nothing to spawn —
    the engine's own switch notification is the whole story), manual-restart
    never calls it (nothing safe to spawn), auto-restart calls it — but only
    when *interactive* is True, so an unattended timer poll never spawns
    anything (SAFETY).
    """
    rung = effective_rung(
        provider,
        interactive=interactive,
        agy_ide_running=agy_ide_running,
        verdicts=verdicts,
    )
    return resume if rung == "auto-restart" else None


def manual_restart_message(provider: str, from_profile: str, to_profile: str) -> str:
    """The manual-restart rung's message — explicitly tells the user to restart."""
    return i18n.t(
        "restart.manual",
        provider=provider,
        from_profile=from_profile,
        to_profile=to_profile,
    )
