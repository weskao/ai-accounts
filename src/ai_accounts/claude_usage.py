"""Claude Code OAuth usage lookup for claude-accounts.

Reads the subscription usage windows (5-hour session + 7-day) from the OAuth
usage endpoint using a profile's ``accessToken``. Never prints tokens — only
the returned utilization percentages and reset times. Shares the table/format
helpers with ``usage_format`` so every account tool renders usage identically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Final, TypeAlias

from . import _utils as u
from . import autoswitch
from ._utils import clamp_percent, finite_number
from .usage_format import (
    ResetVouchers,
    UsageWindow,
    format_elapsed,
    format_unix_time_compact,
)
from .usage_format import parse_iso8601 as _parse_iso8601

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonDict: TypeAlias = dict[str, JsonValue]

_PLAIN_USAGE_URL: Final = "https://api.anthropic.com/api/oauth/usage"
# `?cedar_ember=1` is what makes the response carry the reset-voucher block (else it is null).
USAGE_URL: Final = f"{_PLAIN_USAGE_URL}?cedar_ember=1"
# If the server ever rejects the `cedar_ember` param, fall back to the plain URL so the
# 5h/7d windows (and autoswitch) never depend on voucher support.
_PARAM_REJECTED: Final = ("HTTP 400", "HTTP 404")
# The OAuth usage endpoint rejects the request without this beta opt-in header.
_BETA_HEADER: Final = "oauth-2025-04-20"
# The server reports the vouchers as ineligible ("surface") unless the User-Agent looks like
# the CLI. A pinned version (not `claude --version`, which would cost a subprocess per call);
# bump it if `ineligible_reason` ever turns "cli_version". CLAUDE_USAGE_USER_AGENT overrides.
_CLI_VERSION: Final = "2.1.296"
_USER_AGENT: Final = os.environ.get(
    "CLAUDE_USAGE_USER_AGENT", f"claude-cli/{_CLI_VERSION} (external, cli)"
)

_FIVE_HOUR_MINUTES: Final = 5 * 60
_SEVEN_DAY_MINUTES: Final = 7 * 24 * 60

# The endpoint rate-limits per token (429, then ~30-60 min of refusals), and one timer tick
# alone asks twice (auto-switch, then quota-reset). Below the default 5-minute tick, so every
# tick still gets a new reading.
_CACHE_TTL_SEC: Final = 120
_CACHE_KEEP_SEC: Final = 24 * 3600
# The server and Claude Code round the same reset time differently.
_SAME_WINDOW_SEC: Final = 60
_RETRY_AFTER: Final = re.compile(r"retry after (\d+)s")


@dataclass(frozen=True, slots=True)
class ExtraUsage:
    """Paid extra usage ("credits") this month, from the ``extra_usage`` block. Amounts
    are in minor units (cents) as the server sends them; ``decimals`` says how many."""

    used_minor: int
    limit_minor: int | None
    decimals: int
    currency: str
    percent: int | None


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    five_hour: UsageWindow | None
    seven_day: UsageWindow | None
    plan: str | None
    refreshed_at: int | None
    error: str | None
    reset_vouchers: ResetVouchers = ResetVouchers()
    credits: ExtraUsage | None = None
    fable_seven_day: UsageWindow | None = None


def _window(data: JsonValue, window_minutes: int) -> UsageWindow | None:
    if not isinstance(data, dict):
        return None
    used = data.get("utilization")
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        return None
    percentage = max(0, min(100, round(used)))
    return UsageWindow(
        percentage=percentage,
        reset_time=_parse_iso8601(data.get("resets_at")),
        window_minutes=window_minutes,
    )


def _fable_window(limits: JsonValue) -> UsageWindow | None:
    """The Fable-only weekly cap: the ``limits`` entry of kind ``weekly_scoped`` whose
    ``scope.model.display_name`` is Fable (``seven_day_opus``/``_sonnet`` stay null for it)."""
    for limit in limits if isinstance(limits, list) else ():
        if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
            continue
        scope = limit.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        if isinstance(model, dict) and str(model.get("display_name", "")).lower() == "fable":
            return _window({"utilization": limit.get("percent"), "resets_at": limit.get("resets_at")},
                           _SEVEN_DAY_MINUTES)
    return None


# `ineligible_reason` values that describe the ACCOUNT (so "0 vouchers" is true). Any other
# reason — "surface" / "cli_version" (our client looks wrong) or one we have never seen — says
# nothing about the account, so it stays unknown rather than a misleading 0.
_ACCOUNT_LEVEL_REASONS: Final = frozenset(
    {"tier", "tenure", "no_weekly_limit", "weekly_limit", "not_at_wall", "extra_usage",
     "other_experiment", "mobile"}
)


def _vouchers(cedar_ember: JsonValue, now: float | None = None) -> ResetVouchers:
    """Reset vouchers from the ``cedar_ember`` block: the SUM of ``resets_left`` over all
    still-usable grants, and one ``ends_at`` per voucher (a grant's vouchers share it). ``eligible: false`` with an
    account-level reason means none (count 0); with a client-level or unknown reason it is
    unknown. A missing/odd block is unknown (``count=None``) so a schema change can never break
    the usage windows parsed alongside it. Grants with ``usable_now: false`` or already ended
    are skipped."""
    if not isinstance(cedar_ember, dict):
        return ResetVouchers()
    if cedar_ember.get("eligible") is False:
        known = cedar_ember.get("ineligible_reason") in _ACCOUNT_LEVEL_REASONS
        return ResetVouchers(count=0 if known else None)
    grants = cedar_ember.get("grants")
    if not isinstance(grants, list):
        return ResetVouchers()
    now = time.time() if now is None else now
    count = 0
    expiries: list[int] = []
    for grant in grants:
        if not isinstance(grant, dict) or grant.get("usable_now") is False:
            continue
        left = grant.get("resets_left")
        if isinstance(left, bool) or not isinstance(left, int) or left <= 0:
            continue
        ends_at = _parse_iso8601(grant.get("ends_at"))
        if ends_at is not None and ends_at <= now:
            continue
        count += left
        if ends_at is not None:
            expiries.extend([ends_at] * left)
    return ResetVouchers(count=count, expires_at=tuple(sorted(expiries)))


def _credits(block: JsonValue) -> ExtraUsage | None:
    """:class:`ExtraUsage` from the ``extra_usage`` block; ``None`` when it is off,
    missing or odd, so a schema change never breaks the windows parsed alongside it."""
    if not isinstance(block, dict) or block.get("is_enabled") is not True:
        return None
    used = finite_number(block.get("used_credits"))
    decimals = block.get("decimal_places", 2)
    if used is None or isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 4:
        return None
    limit = finite_number(block.get("monthly_limit"))
    currency = block.get("currency")
    return ExtraUsage(
        used_minor=round(used),
        limit_minor=None if limit is None else round(limit),
        decimals=decimals,
        currency=currency if isinstance(currency, str) and currency else "USD",
        percent=clamp_percent(block.get("utilization")),
    )


def _credits_reset_on(today: date | None) -> date:
    # shortcut: the reply has no reset date; assumes calendar-month billing (Claude Code
    # shows "resets Nov 1"). Read a server date instead if one ever appears.
    today = today or date.today()
    return date(today.year + today.month // 12, today.month % 12 + 1, 1)


def _money(minor: int, credits: ExtraUsage) -> str:
    amount = f"{minor / 10 ** credits.decimals:.{credits.decimals}f}"
    return f"${amount}" if credits.currency == "USD" else f"{credits.currency} {amount}"


def format_credits(credits: ExtraUsage | None, *, now: float | None = None) -> str:
    """Two-line table cell ``66% · $66.26 / $100.00`` + ``resets 20d 7h`` (time left,
    like RESETS EXPIRE); ``—`` when unknown."""
    if credits is None:
        return "—"
    now = time.time() if now is None else now
    spent = _money(credits.used_minor, credits)
    if credits.limit_minor is not None:
        spent += f" / {_money(credits.limit_minor, credits)}"
    reset_at = datetime.combine(_credits_reset_on(date.fromtimestamp(now)), datetime.min.time()).timestamp()
    parts = [f"{credits.percent}%"] if credits.percent is not None else []
    return " · ".join([*parts, spent]) + f"\nresets {format_elapsed(int(reset_at - now))}"


def credits_json(credits: ExtraUsage | None, *, today: date | None = None) -> dict[str, object] | None:
    """``--json`` form of :class:`ExtraUsage` in major units (``None`` in, ``None`` out)."""
    if credits is None:
        return None
    scale = 10 ** credits.decimals
    return {
        "used": credits.used_minor / scale,
        "limit": None if credits.limit_minor is None else credits.limit_minor / scale,
        "currency": credits.currency,
        "percent": credits.percent,
        "resets_on": _credits_reset_on(today).isoformat(),
    }


def _rate_limited(retry_after: int) -> str:
    return f"HTTP 429 from usage endpoint (retry after {retry_after}s)"


def _request_usage(access_token: str, *, timeout: float, url: str = USAGE_URL) -> JsonDict | str:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "anthropic-beta": _BETA_HEADER,
            "User-Agent": _USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        retry = (exc.headers or {}).get("Retry-After", "")
        if exc.code == 429 and retry.isdigit():
            return _rate_limited(int(retry))
        return f"HTTP {exc.code} from usage endpoint"
    except (urllib.error.URLError, OSError):
        return "network error"
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "invalid response"
    if isinstance(raw, dict):
        return raw
    return "usage endpoint returned non-object JSON"


def _cache_path() -> Path:
    return autoswitch.config_path().parent / "claude" / "usage-cache.json"


def _live_path() -> Path:
    """5h/7d numbers Claude Code reported itself, saved by a statusline (see README):
    ``{"<7d reset epoch>": {"seen_at", "five_hour", "seven_day"}}``."""
    return _cache_path().with_name("live-usage.json")


def _cache_key(access_token: str) -> str:
    # Only for logins without an account id: a rotated token then starts with no history.
    return hashlib.sha256(access_token.encode("utf-8")).hexdigest()[:16]


def _age(entry: JsonDict, field: str, now: float) -> float | None:
    """Seconds since the *field* timestamp; ``None`` when missing, junk or in the future."""
    stamp = finite_number(entry.get(field))
    return now - stamp if stamp is not None and stamp <= now else None


def _remember(key: str, fields: JsonDict, now: float) -> None:
    """Merge *fields* into *key*'s cache entry and drop entries nobody updated for a day.
    Best effort: a cache that cannot be written must never break the lookup."""
    path = _cache_path()
    try:
        with u.file_lock(path.with_suffix(".lock"), timeout=2) as locked:
            if not locked:
                return
            cache = {
                k: entry
                for k, entry in autoswitch._read_json(path).items()
                if isinstance(entry, dict)
                and any(
                    (age := _age(entry, field, now)) is not None and age < _CACHE_KEEP_SEC
                    for field in ("fetched_at", "limited_at")
                )
            }
            cache[key] = {**cache.get(key, {}), **fields}
            u.atomic_write_json(path, cache)
    except OSError:
        return


def _snapshot(reply: JsonDict, plan: str | None, fetched_at: int, error: str | None = None) -> UsageSnapshot:
    return UsageSnapshot(
        five_hour=_window(reply.get("five_hour"), _FIVE_HOUR_MINUTES),
        seven_day=_window(reply.get("seven_day"), _SEVEN_DAY_MINUTES),
        plan=plan,
        refreshed_at=fetched_at,
        error=error,
        reset_vouchers=_vouchers(reply.get("cedar_ember")),
        credits=_credits(reply.get("extra_usage")),
        fable_seven_day=_fable_window(reply.get("limits")),
    )


def _last_reading(entry: JsonDict, plan: str | None, now: float, error: str | None = None) -> UsageSnapshot | None:
    """The cached reply, minus every window that has reset since: its new usage is unknown."""
    reply, age = entry.get("reply"), _age(entry, "fetched_at", now)
    if not isinstance(reply, dict) or age is None or age >= _CACHE_KEEP_SEC:
        return None
    snapshot = _snapshot(reply, plan, int(now - age), error)
    ended = {
        name: None
        for name in ("five_hour", "seven_day", "fable_seven_day")
        if (window := getattr(snapshot, name)) and window.reset_time is not None and window.reset_time <= now
    }
    return replace(snapshot, **ended)


def _live_window(data: JsonValue, window_minutes: int, now: float) -> UsageWindow | None:
    if not isinstance(data, dict):
        return None
    used, reset = clamp_percent(data.get("used_percentage")), finite_number(data.get("resets_at"))
    if used is None or reset is None or reset <= now:
        return None
    return UsageWindow(used, int(reset), window_minutes)


def with_live_windows(
    snapshot: UsageSnapshot, account: str | None, *, others: list[str | None], active: bool
) -> UsageSnapshot:
    """*snapshot* with newer 5h/7d numbers from :func:`_live_path`, when they are *account*'s.

    Those numbers name no account, only their 7-day window. They are *account*'s when that
    window is the one its last reply had, or, for the *active* account without a reply yet,
    when every other saved account's window is known and differs. ``error`` is kept: the
    Fable window and vouchers still come from the endpoint.
    """
    if account is None:
        return snapshot
    now, cache = time.time(), autoswitch._read_json(_cache_path())

    def week_end(name: str | None) -> int | None:
        entry = cache.get(name) if name else None
        last = _last_reading(entry, None, now) if isinstance(entry, dict) else None
        return last.seven_day.reset_time if last and last.seven_day else None

    mine, rest = week_end(account), [week_end(name) for name in others]
    for entry in autoswitch._read_json(_live_path()).values():
        if not isinstance(entry, dict):
            continue
        week = _live_window(entry.get("seven_day"), _SEVEN_DAY_MINUTES, now)
        seen_at = finite_number(entry.get("seen_at"))
        if week is None or week.reset_time is None or seen_at is None:
            continue
        if not (snapshot.refreshed_at or 0) < seen_at <= now:
            continue
        if mine is not None:
            matches = abs(week.reset_time - mine) <= _SAME_WINDOW_SEC
        else:
            matches = active and all(
                end is not None and abs(week.reset_time - end) > _SAME_WINDOW_SEC for end in rest
            )
        if matches:
            five_hour = _live_window(entry.get("five_hour"), _FIVE_HOUR_MINUTES, now)
            snapshot = replace(snapshot, five_hour=five_hour, seven_day=week, refreshed_at=int(seen_at))
    return snapshot


def fetch_usage(
    access_token: str | None, *, plan: str | None = None, timeout: float = 20, account: str | None = None
) -> UsageSnapshot:
    """The 5-hour and 7-day usage windows for one OAuth access token. Replies are kept per
    *account* (``claude_accounts._account_id``), so they outlive a token refresh.

    A reply younger than ``_CACHE_TTL_SEC`` is reused. While the endpoint rate-limits this
    token nothing is sent; the last reading comes back with its own ``refreshed_at`` and
    ``error`` still set, so a caller that needs live numbers can tell.
    """
    if not access_token:
        return UsageSnapshot(None, None, plan, None, "missing access token")
    now = time.time()
    key = account or _cache_key(access_token)
    cached = autoswitch._read_json(_cache_path()).get(key)
    entry: JsonDict = cached if isinstance(cached, dict) else {}

    limited_for = _age(entry, "limited_at", now)
    retry_after = finite_number(entry.get("retry_after")) or 0
    if limited_for is not None and limited_for < retry_after:
        error = _rate_limited(int(retry_after - limited_for))
        return _last_reading(entry, plan, now, error) or UsageSnapshot(None, None, plan, None, error)
    age = _age(entry, "fetched_at", now)
    if age is not None and age < _CACHE_TTL_SEC and (recent := _last_reading(entry, plan, now)):
        return recent

    result = _request_usage(access_token, timeout=timeout)
    if isinstance(result, str) and result.startswith(_PARAM_REJECTED):
        result = _request_usage(access_token, timeout=timeout, url=_PLAIN_USAGE_URL)
    now = time.time()
    if isinstance(result, str):
        last = None
        if result.startswith("HTTP 429"):
            last = _last_reading(entry, plan, now, result)
            if retry := _RETRY_AFTER.search(result):
                _remember(key, {"limited_at": int(now), "retry_after": int(retry.group(1))}, now)
        return last or UsageSnapshot(None, None, plan, None, result)
    _remember(key, {"fetched_at": int(now), "reply": result, "retry_after": 0}, now)
    return _snapshot(result, plan, int(now))


def _format_error(error: str) -> str:
    if error.startswith("HTTP "):
        retry = _RETRY_AFTER.search(error)
        after = f" · {format_elapsed(int(retry.group(1)))}" if retry and int(retry.group(1)) else ""
        return "ERR " + error.split()[1] + after
    if error == "network error":
        return "ERR network"
    if error == "missing access token":
        return "ERR auth"
    return "ERR usage"


def format_refreshed_at(snapshot: UsageSnapshot) -> str:
    if snapshot.error:
        error = _format_error(snapshot.error)
        if snapshot.refreshed_at is None:
            return error
        return f"{format_unix_time_compact(snapshot.refreshed_at)}\n{error}"
    return format_unix_time_compact(snapshot.refreshed_at)
