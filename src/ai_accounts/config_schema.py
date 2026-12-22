"""Declarative schema for every ai-accounts config key — the single source of truth.

Canonical here: the ordered :data:`FIELDS` tuple. One :class:`Field` entry per
config key carries its type, default, allowed values, range, masked-ness, human
label and help text, plus the parser derived from those facts. **Adding a
setting means appending one entry here and nothing else** — there is no
per-key ``if``/``elif`` chain anywhere; parsing and display dispatch on the
descriptor. :data:`NOTIFY_CHANNELS` and :func:`mask_secret` also live here
because the schema needs them to describe itself.

Delegated elsewhere: reading, writing and merging the config file
(:mod:`ai_accounts.autoswitch` — ``load_config``/``save_config``/``config_flag``),
and the CLI surface that prints these values (``ai_accounts``).

Dependency direction (deliberate, do not invert): this module imports only
:mod:`ai_accounts.i18n` and :mod:`ai_accounts.providers` — both leaves, so the
``language`` field and the per-CLI update switches come from the real lists
instead of hand-kept copies. :mod:`ai_accounts.autoswitch` imports it,
derives ``DEFAULTS``/``NOTIFY_CHANNELS`` from it, and keeps its historical
``_mask`` name as an alias of :func:`mask_secret` for its own callers.
Importing ``autoswitch`` from here would be a cycle.

Callers: consume :func:`parse_value` / :func:`format_value` rather than
re-deriving a key's type from its default — a hand-kept second list is how a
new flag ends up stored as the truthy *string* ``"false"``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

import telegram_kit

from ai_accounts import i18n
from ai_accounts.providers import PROVIDERS

NOTIFY_CHANNELS = ("desktop", "telegram", "none")

# Quota window choices, with the default first.
SWITCH_WINDOWS = ("1week", "5h", "either")

# How often an update job may check, in seconds. The unit letter also names the
# `elapsed.*` message each choice is displayed with.
UPDATE_INTERVALS = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "3h": 10800, "6h": 21600, "12h": 43200, "1d": 86400,
}

_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


def mask_secret(secret: str) -> str:
    """Stars, plus at most the last 4 chars — never enough to reuse."""
    if not secret:
        return ""
    return "*" * 8 + secret[-4:] if len(secret) > 12 else "*" * 8


@dataclass(frozen=True)
class Field:
    """One config key, described completely enough to parse and display it."""

    key: str
    type: type
    default: object
    label: str  # English source text; translations live in i18n.MESSAGES
    help: str  # English source text; translations live in i18n.MESSAGES
    choices: tuple[str, ...] | None = None
    minimum: int | None = None
    maximum: int | None = None
    # An int field with this set never rejects an in-range-adjacent number —
    # it clamps to `minimum`/`maximum` instead of raising. Only a genuinely
    # non-numeric value still errors (see `_parse`).
    clamp: bool = False
    masked: bool = False
    group: str | None = None
    # None means shared; otherwise only these CLI menus/listings show the field.
    programs: tuple[str, ...] | None = None
    # Optional display names for `choices`, as a callable so a label can depend
    # on the active language (or on what "auto" currently resolves to). The
    # STORED value is always the choice itself — this only affects rendering.
    choice_labels: Callable[[str | None], dict[str, str]] | None = None
    # Optional live demo of the CURRENT value, as pre-rendered display lines.
    # The menu paints it under the rows while this field is selected, so a
    # setting whose whole effect is visual (how a table is painted) can be
    # judged by looking instead of by reading its help text. A field without
    # one simply shows nothing — the menu stays schema-driven either way.
    preview: Callable[[object], list[str]] | None = None
    # Longest a typed string value may grow to — a paste-flood/held-key
    # backstop, not a format check. Only meaningful for an unchoiced str field.
    max_len: int | None = None
    # A bool key whose feature only runs inside the scheduled timer
    # (`autoswitch_timer.run_once`): turning it on without the timer installed
    # does nothing, so the menu offers to install it and `doctor` flags it.
    needs_timer: bool = False
    # The OS timer is registered with this value baked in (its interval), so
    # changing it re-registers an already-installed timer — see
    # `config_menu._save_config`. A timer that is not installed is left alone.
    reregisters_timer: bool = False
    # The module whose `sync()` registers, re-registers or removes its OS job
    # to match the settings; it runs after every save of this value.
    syncs_job: str | None = None
    # The key of the row that opens the page this field lives on. None = the
    # main list. The numbered fallback has no pages and lists it under that row.
    page: str | None = None
    # Optional dim remark after the value, e.g. "not installed".
    note: Callable[[str | None], str] | None = None
    # Shares one help message between fields that differ only in `label`, which
    # is then a product name and is never translated.
    help_key: str | None = None

    def display_group(self, lang: str | None = None) -> str | None:
        """This field's group heading in *lang*, if it has one.

        *lang* is passed by the menu so an unsaved language change previews
        immediately; omitted, it uses the stored setting.
        """
        if self.group is None:
            return None
        return i18n.t(f"group.{self.group}", lang=lang, default=self.group)

    def display_label(self, lang: str | None = None) -> str:
        """This field's label in *lang*, English if untranslated."""
        return i18n.t(f"config.{self.key}.label", lang=lang, default=self.label)

    def display_preview(self, value: object) -> list[str]:
        """This field's demo of *value* as display lines, ``[]`` if it has none."""
        return list(self.preview(value)) if self.preview is not None else []

    def display_help(self, lang: str | None = None, value: object = None) -> str:
        """This field's help text in *lang*, English if untranslated.

        *value* (falling back to this field's own default) fills a
        ``{value}``/``{remaining}`` placeholder in the text, so e.g. the
        threshold's help stays in sync with whatever it is currently set to
        instead of a hardcoded "90%"/"10%". ``remaining`` is how far *value*
        sits below ``maximum`` — only meaningful for a field that declares
        one. ``{name}`` is this field's label, for a shared ``help_key``. A
        help text without placeholders is unaffected.
        """
        text = i18n.t(f"config.{self.help_key or self.key}.help", lang=lang, default=self.help)
        if value is None:
            value = self.default
        fmt: dict[str, object] = {"value": value, "name": self.label}
        if self.maximum is not None and isinstance(value, int):
            fmt["remaining"] = self.maximum - value
        return text.format(**fmt)

    @property
    def parse(self) -> Callable[[str], object]:
        """This field's parser — a callable, so a menu can hold on to it."""
        return self._parse

    def _parse(self, raw: str) -> object:
        """*raw* as this field's type, or ``ValueError`` with a CLI-ready message."""
        if self.type is bool:
            lowered = raw.strip().lower()
            if lowered in _TRUE:
                return True
            if lowered in _FALSE:
                return False
            raise ValueError(
                i18n.t(
                    "error.bool",
                    default="expected a boolean (true/false), got {raw}",
                    raw=repr(raw),
                )
            )
        if self.type is int:
            try:
                value = int(raw)
            except ValueError:
                raise ValueError(self._range_error(repr(raw))) from None
            if self.clamp:
                if self.minimum is not None:
                    value = max(value, self.minimum)
                if self.maximum is not None:
                    value = min(value, self.maximum)
                return value
            if not self._in_range(value):
                raise ValueError(self._range_error(str(value)))
            return value
        if self.choices is not None and raw not in self.choices:
            raise ValueError(
                i18n.t(
                    "error.choice",
                    default="{key} must be one of {choices}, got {raw}",
                    key=self.key,
                    choices=", ".join(self.choices),
                    raw=repr(raw),
                )
            )
        if self.max_len is not None and len(raw) > self.max_len:
            raise ValueError(
                i18n.t(
                    "error.max_len",
                    default="{key} must be at most {max_len} characters, got {length}",
                    key=self.key,
                    max_len=self.max_len,
                    length=len(raw),
                )
            )
        return raw

    def format(self, value: object) -> str:
        """*value* as the CLI prints it — masked when this field holds a secret.

        Round-trippable on purpose: whatever this returns for a non-masked
        field must parse back, because ``config get`` output is what a script
        feeds to ``config set``. Human-readable choice names belong to
        :meth:`display_value`, which is the interactive menu's form.
        """
        if self.masked:
            return mask_secret(str(value))
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    def display_value(self, value: object, lang: str | None = None) -> str:
        """*value* as the interactive menu shows it — names, not raw codes.

        Differs from :meth:`format` in two places: a bool renders as the
        toggle state a settings screen reads better with (``On``/``Off``,
        ``開啟``/``關閉``) rather than the literal ``true``/``false`` a script
        would parse, and a field declaring ``choice_labels`` renders the
        stored code (``zh-TW``) as its name (``繁體中文``). Not
        round-trippable, and not used by ``config get``/``set`` for that
        reason.
        """
        if self.masked:
            return self.format(value)
        if isinstance(value, bool):
            return i18n.t(
                "value.on" if value else "value.off", lang=lang, default="On" if value else "Off"
            )
        if self.choice_labels is None:
            return self.format(value)
        return self.choice_labels(lang).get(str(value), self.format(value))

    def _range_error(self, raw: str) -> str:
        bounds = f" {self.minimum}-{self.maximum}" if self.minimum is not None else ""
        return i18n.t(
            "error.int",
            default="{key} must be an integer{bounds}, got {raw}",
            key=self.key,
            bounds=bounds,
            raw=raw,
        )

    def _in_range(self, value: int) -> bool:
        return (self.minimum is None or value >= self.minimum) and (
            self.maximum is None or value <= self.maximum
        )


def _table_style_demo(value: object) -> list[str]:
    """A three-row sample table painted in *value*'s style — the ``table_style``
    row's live demo, so the choice is made by looking at it.

    Three rows because the zebra stripe only exists between them, and colored
    usage cells because a banded row's re-arming (``_present._reband``) is
    exactly what ``modern`` has to get right. ``_present`` is imported lazily
    to keep this module's import graph the leaf its docstring promises.
    """
    from ai_accounts import _present
    from ai_accounts._utils import RESET

    def used(percentage: int) -> str:
        return f"{_present.usage_color(percentage)}{percentage}%{RESET}"

    rows = [
        {"account": "work", "used": used(42)},
        {"account": "personal", "used": used(88)},
        {"account": "spare", "used": used(7)},
    ]
    style = value if isinstance(value, str) else None
    return _present.table_lines(rows, (("ACCOUNT", "account"), ("USED", "used")), style=style)


# ── the schema (append here to add a setting; nothing else to touch) ─────────

# Quota-reset notifications: vibe has zero reset windows to watch
# (providers.PROVIDERS' `reset_windows`), so this has no effect for it.
# agy is included — its readings come from its local usage cache rather
# than a live probe, but the setting does govern them.
_RESET_NOTIFY_PROGRAMS = (
    "ai-accounts",
    "agy-accounts",
    "claude-accounts",
    "codex-accounts",
    "copilot-accounts",
    "devin-accounts",
    "grok-accounts",
)

def _interval_labels(lang: str | None) -> dict[str, str]:
    return {choice: i18n.t(f"elapsed.{choice[-1]}", lang=lang, n=choice[:-1]) for choice in UPDATE_INTERVALS}


def _cli_note(key: str) -> Callable[[str | None], str]:
    def note(lang: str | None) -> str:
        # Here, not at the top: it imports autoswitch, which imports this module.
        from ai_accounts import cli_update

        return cli_update.note(key, lang)

    return note


FIELDS: tuple[Field, ...] = (
    Field(
        key="enabled",
        type=bool,
        default=False,
        label="Enable automatic switching",
        help="When the active account reaches the limit below, switch to the saved account with the most quota left.",
        group="Automatic switching",
        needs_timer=True,
    ),
    Field(
        key="switch_when_used_pct",
        type=int,
        default=90,
        minimum=0,
        maximum=100,
        clamp=True,
        label="↳ Switch at usage (%)",
        help="Start switching at this usage. {value}% means the active account has {remaining}% quota left.",
        group="Automatic switching",
    ),
    Field(
        key="switch_window",
        type=str,
        default="1week",
        choices=SWITCH_WINDOWS,
        label="↳ Quota window",
        help="Switch when the weekly window, the short window, or either one reaches the threshold.",
        choice_labels=lambda lang: {
            "1week": "1 week",
            "either": i18n.t("config.switch_window.either", lang=lang, default="5h or 1 week"),
        },
        group="Automatic switching",
    ),
    Field(
        key="notify",
        type=str,
        default="desktop",
        choices=NOTIFY_CHANNELS,
        label="Notifications",
        help="Where notifications are sent: desktop, telegram or none.",
        group="Notifications",
    ),
    Field(
        key="telegram_bot_token",
        type=str,
        default="",
        masked=True,
        max_len=telegram_kit.MAX_TOKEN_LEN,
        label="Telegram bot token",
        help="Bot API token used when notify is telegram (masked on display).",
        group="Notifications",
    ),
    Field(
        key="telegram_chat_id",
        type=str,
        default="",
        max_len=telegram_kit.MAX_CHAT_ID_LEN,
        label="Telegram chat id",
        help="Bot API chat id that receives the notification.",
        group="Notifications",
    ),
    Field(
        key="reset_notify",
        programs=_RESET_NOTIFY_PROGRAMS,
        type=bool,
        default=True,
        label="Notify on quota reset",
        help="Notify when a provider's quota window resets and full quota is available again.",
        group="Notifications",
        needs_timer=True,
    ),
    Field(
        key="reset_notify_min_used_pct",
        programs=_RESET_NOTIFY_PROGRAMS,
        type=int,
        default=90,
        minimum=0,
        maximum=100,
        clamp=True,
        label="↳ Minimum usage before reset (%)",
        help="Notify at {value}% prior usage or higher. Codex also reports confirmed early resets below this threshold.",
        group="Notifications",
    ),
    Field(
        # Key keeps its old name: renaming it would orphan saved configs.
        key="timer_interval_min",
        programs=_RESET_NOTIFY_PROGRAMS,
        type=int,
        default=5,
        minimum=1,
        maximum=60,
        clamp=True,
        label="↳ Quota check interval (minutes)",
        help="Minutes between scheduled auto-switch and quota-reset checks. Token refresh and voucher expiry checks run at most every 30 minutes.",
        group="Notifications",
        reregisters_timer=True,
    ),
    # Reset-voucher (RESETS EXPIRE) reminders: any provider whose `list --json`
    # rows carry `reset_vouchers` is covered — add its program here when it does.
    Field(
        key="reset_expiry_notify",
        programs=("ai-accounts", "claude-accounts", "codex-accounts"),
        type=bool,
        default=True,
        label="Notify before a reset voucher expires",
        help="Remind when an unused reset voucher (RESETS EXPIRE) is about to expire.",
        group="Notifications",
        needs_timer=True,
    ),
    Field(
        key="reset_expiry_notify_hours",
        programs=("ai-accounts", "claude-accounts", "codex-accounts"),
        type=int,
        default=72,
        minimum=1,
        maximum=720,
        clamp=True,
        label="↳ Remind this many hours ahead",
        help="Remind when a reset voucher has less than {value} hours left, and again in its final 6 hours.",
        group="Notifications",
    ),
    Field(
        key="agy_blind_switch",
        programs=("ai-accounts", "agy-accounts"),
        type=bool,
        default=False,
        label="Antigravity blind switch",
        help="agy reports quota only for the live session: switch even though the candidate's own quota cannot be verified first.",
        group="Provider behavior",
    ),
    Field(
        key="agy_list_cached_usage",
        programs=("ai-accounts", "agy-accounts"),
        type=bool,
        default=True,
        label="Cache inactive Antigravity accounts",
        help="On: current account queried live, others show their last saved reading (may be stale; refresh all with agy-accounts list --refresh). Off: every account is queried live, slower.",
        group="Provider behavior",
    ),
    Field(
        key="language",
        type=str,
        # Resolved once, at import — the OS locale of this process's own start,
        # not the "auto" sentinel: only real languages are valid choices (see
        # `choices` below), and a field's default must be one of them.
        default=i18n.system_language(),
        choices=i18n.CHOICES,
        choice_labels=i18n.language_labels,
        label="Language",
        help="Language of notifications and of this menu. Follows the OS locale until you pick one.",
        group="General",
    ),
    Field(
        key="layout",
        type=str,
        default="auto",
        choices=("auto", "wide", "narrow"),
        label="Output layout",
        help="How command output is laid out: auto follows the terminal width, wide is the full desktop table, narrow is a stacked layout for phone-width terminals.",
        group="General",
    ),
    Field(
        key="table_style",
        type=str,
        default="modern",
        choices=("modern", "classic"),
        label="Table style",
        help="How tables and panels are painted: modern rounds and dims the frame, bands the header and stripes every second row; classic is the plain full-brightness grid (also the safer pick on a light terminal).",
        group="General",
        preview=_table_style_demo,
    ),
    Field(
        key="token_refresh",
        type=bool,
        default=True,
        label="Automatic token refresh",
        help="Refresh OAuth tokens on the scheduled timer, independent of auto-switch.",
        group="General",
        needs_timer=True,
    ),
    Field(
        key="update_check",
        type=bool,
        default=True,
        label="Announce new ai-accounts versions",
        help="After a command, say when a newer ai-accounts release is on GitHub (checked in the background, at most every 10 minutes).",
        group="General",
    ),
    Field(
        key="auto_update",
        type=bool,
        default=True,
        label="Update ai-accounts automatically",
        help="Install a new ai-accounts release by itself, from a scheduled job of its own, and tell you through the notification channel above. Time spent powered off is caught up with a single check at boot.",
        group="General",
        syncs_job="auto_update",
    ),
    Field(
        key="auto_update_interval",
        type=str,
        default="1h",
        choices=tuple(UPDATE_INTERVALS),
        choice_labels=_interval_labels,
        label="↳ Version check interval",
        help="How often to look for a new ai-accounts version. Only used while the setting above is on. The first check runs one interval after this is scheduled.",
        group="General",
        syncs_job="auto_update",
    ),
    Field(
        key="cli_update",
        type=bool,
        default=True,
        label="Update AI CLIs automatically",
        help="Keep the installed AI CLIs (codex, claude, …) up to date from a scheduled job, even while one is in use, and send the result through your notification channel. Press Enter for one switch per CLI.",
        group="General",
        syncs_job="cli_update",
    ),
    Field(
        key="cli_update_interval",
        type=str,
        default="1h",
        choices=tuple(UPDATE_INTERVALS),
        choice_labels=_interval_labels,
        label="↳ CLI update interval",
        help="How often the AI CLIs are updated. Only used while the setting above is on. The first update runs one interval after this is scheduled.",
        group="General",
        syncs_job="cli_update",
    ),
    *(
        Field(
            key=f"cli_update_{provider.key}",
            type=bool,
            default=True,
            label=provider.binary,
            help="Include {name} in the automatic updates. A CLI that is not installed is skipped.",
            help_key="cli_update_each",
            group="AI CLIs",
            page="cli_update",
            note=_cli_note(provider.key),
        )
        for provider in PROVIDERS
    ),
)


def interval_sec(key: str, cfg: Mapping[str, object]) -> int:
    """The interval setting *key* in seconds; a hand-edited junk value reads as the default."""
    return UPDATE_INTERVALS.get(str(cfg.get(key)), UPDATE_INTERVALS[str(_require(key).default)])


def field(key: str) -> Field | None:
    """The descriptor for *key*, or ``None`` if no such setting is declared."""
    return next((f for f in FIELDS if f.key == key), None)


def defaults() -> dict[str, object]:
    """Every key's default — the mapping ``autoswitch.DEFAULTS`` is built from."""
    return {f.key: f.default for f in FIELDS}


def _require(key: str) -> Field:
    found = field(key)
    if found is None:
        raise ValueError(f"unknown config key {key!r}")
    return found


def parse_value(key: str, raw: str) -> object:
    """*raw* parsed as *key*'s type, or ``ValueError`` with a CLI-ready message."""
    return _require(key).parse(raw)


def format_value(key: str, value: object) -> str:
    """*value* rendered for display, honouring *key*'s masked flag."""
    return _require(key).format(value)
