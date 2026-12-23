from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Container, Hashable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, TypeAlias, TypeVar

from ._utils import BOLD, DIM, GREEN, RESET, YELLOW, log_yellow

K = TypeVar("K")

JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonDict: TypeAlias = dict[str, JsonValue]

USAGE_URL: Final = "https://chatgpt.com/backend-api/wham/usage"
# Read-only listing of reset vouchers (per-voucher expiry). Never the sibling `.../consume` POST.
RESET_CREDITS_URL: Final = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
_RESET_CREDITS_TIMEOUT: Final = 5
# Internal opt-out for callers that only need windows/percentages (quota_reset shells
# `list --json` on every timer tick); the voucher count still comes free with the usage GET.
SKIP_RESET_EXPIRY_ENV: Final = "AI_ACCOUNTS_SKIP_RESET_EXPIRY"
_USAGE_CELL_RE: Final = re.compile(
    r"^(?P<color>(?:\033\[[0-9;]*m)*)(?P<percent>\d+)%(?P<reset>\033\[0m)? · "
    r"(?:(?P<days>\d+)d )?(?P<hours>\d+)h (?P<minutes>\d+)m"
    r"(?: · (?P<used>\d+(?:\.\d+)?)/(?P<entitlement>\d+(?:\.\d+)?) (?P<unit>\S+))?$"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True, slots=True)
class UsageWindow:
    percentage: int
    reset_time: int | None
    window_minutes: int | None


@dataclass(frozen=True, slots=True)
class ResetVouchers:
    """Quota-reset vouchers (重置券) left on an account. ``count`` is ``None`` when
    the provider didn't say (unknown, which is not the same as 0); ``expires_at`` is
    the unix expiry of each voucher still usable, soonest first (may be empty even
    when ``count`` > 0 — the count and the expiries come from separate lookups)."""

    count: int | None = None
    expires_at: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    hourly: UsageWindow | None
    weekly: UsageWindow | None
    refreshed_at: int | None
    error: str | None
    reset_vouchers: ResetVouchers = ResetVouchers()
    plan: str | None = None


def align_usage_cells(rows: list[dict[str, str]], key: str) -> None:
    matches = [match for row in rows if (match := _USAGE_CELL_RE.match(row[key]))]
    if not matches:
        return
    widths = {
        name: max(len(match.group(name) or "") for match in matches)
        for name in ("percent", "days", "hours", "minutes", "used", "entitlement")
    }
    for row, match in zip(rows, (_USAGE_CELL_RE.match(row[key]) for row in rows), strict=True):
        if match is None:
            continue
        days = f"{(match.group('days') or '').rjust(widths['days'])}d " if widths["days"] else ""
        fraction = (
            f" · {match.group('used').rjust(widths['used'])}/"
            f"{match.group('entitlement').rjust(widths['entitlement'])} {match.group('unit')}"
            if match.group("used") is not None
            else ""
        )
        row[key] = (
            f"{match.group('color')}{match.group('percent').rjust(widths['percent'])}%"
            f"{match.group('reset') or ''} · {days}"
            f"{match.group('hours').rjust(widths['hours'])}h "
            f"{match.group('minutes').rjust(widths['minutes'])}m"
            f"{fraction}"
        )


_NUMERIC_CELL_RE: Final = re.compile(
    r"^(?P<color>(?:\033\[[0-9;]*m)*)(?P<number>\d+(?:\.\d+)?)(?P<rest>.*)$"
)


def align_numeric_cells(rows: list[dict[str, str]], key: str) -> None:
    """Right-align the leading number of every ``<number><rest>`` cell in ``key``
    to the widest number in the column, so a quantity column reads down its digits
    (``  0 AIC`` above ``152.4 AIC``) instead of down its left edge.

    Only the number is padded — the unit that trails it keeps its single space, so
    the units line up too. Cells that don't start with a number (``unlimited``,
    ``—``, an error string) are left exactly as they are and the table renderer
    pads them as usual, same as :func:`align_usage_cells` skips non-matching cells.
    Meant for a quantity column; identifier columns (an account id) are not
    quantities and should keep their natural left alignment.
    """
    matches = [match for row in rows if (match := _NUMERIC_CELL_RE.match(row[key]))]
    if not matches:
        return
    width = max(len(match.group("number")) for match in matches)
    for row, match in zip(rows, (_NUMERIC_CELL_RE.match(row[key]) for row in rows), strict=True):
        if match is None:
            continue
        row[key] = f"{match.group('color')}{match.group('number').rjust(width)}{match.group('rest')}"


def capitalize_first(text: str | None) -> str | None:
    """Upper-case only the first character, leaving the rest untouched — unlike
    ``str.capitalize()``, which would lower-case "Google AI Pro" to "Google ai pro"."""
    if not text:
        return text
    return text[:1].upper() + text[1:]


def json_empty_list(json_output: bool) -> bool:
    """For a --json ``list``/``usage`` call with nothing to report: print ``[]``
    and report whether the caller should return 0 immediately. No-op (returns
    False) when not in json mode, so callers can write
    ``if json_empty_list(json_output): return 0`` without a separate branch."""
    if json_output:
        print(json.dumps([]))
    return json_output


def print_no_active_account(provider: str, command: str) -> None:
    """Print the shared "no active account" warning + save/switch hint for a `usage` subcommand."""
    log_yellow(f"⚠️  No active {provider} account detected.")
    print(
        f"{DIM}   Save the current login with: {command} save <name>{RESET}\n"
        f"{DIM}   or activate a saved one with: {command} switch <name>{RESET}",
        file=sys.stderr,
    )


def state_cells(rows: Sequence[tuple[K, Hashable | None]], active: Container[K]) -> list[str]:
    """The STATE column of every `<tool>-accounts list`, one cell per ``(key, identity)`` row.

    ACTIVE for a key in *active*; SAME ACCT for a row whose identity (account id
    or email; None = unknown) another row shares — except the one kept plain per
    account: the active row, else the first.
    """
    groups: dict[Hashable, list[K]] = {}
    for key, identity in rows:
        if identity is not None:
            groups.setdefault(identity, []).append(key)
    same: set[K] = set()
    for group in groups.values():
        if len(group) > 1:
            primary = next((key for key in group if key in active), group[0])
            same.update(key for key in group if key != primary)
    return [
        f"{GREEN}{BOLD}ACTIVE{RESET}" if key in active
        else f"{YELLOW}SAME ACCT{RESET}" if key in same
        else f"{DIM}—{RESET}"
        for key, _ in rows
    ]


def _load_json(path: Path) -> JsonDict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(raw, dict):
        return raw
    return None


def _dict_field(data: JsonDict, key: str) -> JsonDict | None:
    value = data.get(key)
    if isinstance(value, dict):
        return value
    return None


def _str_field(data: JsonDict, key: str) -> str | None:
    value = data.get(key)
    if isinstance(value, str) and value:
        return value
    return None


def _find_str(value: JsonValue, keys: tuple[str, ...]) -> str | None:
    if isinstance(value, dict):
        for key in keys:
            found = _str_field(value, key)
            if found is not None:
                return found
        for child in value.values():
            found = _find_str(child, keys)
            if found is not None:
                return found
    if isinstance(value, list):
        for child in value:
            found = _find_str(child, keys)
            if found is not None:
                return found
    return None


def _number_field(data: JsonDict, key: str) -> int | None:
    value = data.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    return None


def _decode_jwt_payload(token: str | None) -> JsonDict | None:
    if not token or "." not in token:
        return None
    try:
        payload = token.split(".")[1]
        padded = payload.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        raw = json.loads(base64.b64decode(padded).decode("utf-8"))
    except (IndexError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(raw, dict):
        return raw
    return None


def _access_token(auth: JsonDict) -> str | None:
    tokens = _dict_field(auth, "tokens") or {}
    return _str_field(tokens, "access_token") or _str_field(auth, "access_token")


def _account_id(auth: JsonDict, access_token: str) -> str | None:
    tokens = _dict_field(auth, "tokens") or {}
    claims = _decode_jwt_payload(access_token) or {}
    keys = ("chatgpt_account_id", "account_id", "accountId")
    return (
        _str_field(tokens, "account_id")
        or _str_field(auth, "account_id")
        or _find_str(claims, keys)
        or _find_str(_decode_jwt_payload(_str_field(tokens, "id_token") or _str_field(auth, "id_token")), keys)
    )


def _request_json(
    url: str, access_token: str, account_id: str | None, timeout: float, label: str = "usage endpoint"
) -> JsonDict | str:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code} from {label}"
    except (urllib.error.URLError, OSError):
        return "network error"
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "invalid response"

    if isinstance(raw, dict):
        return raw
    return f"{label} returned non-object JSON"


def _request_usage(access_token: str, account_id: str | None) -> JsonDict | str:
    return _request_json(USAGE_URL, access_token, account_id, timeout=20)


def _clamp_percent(value: int) -> int:
    return max(0, min(100, value))


def credential_status_prefix(claims: JsonDict | None) -> tuple[str, str] | None:
    """(text, color) for a malformed or refreshable credential, else ``None``
    so the caller falls through to its own time-based expiry logic. Shared by
    every provider's expiry-status renderer — a live refresh token means the
    account is healthy regardless of the (often short-lived) access token's
    own expiry; a shape-mismatched credential is reported as malformed rather
    than silently reading as expired."""
    if not claims:
        return None
    if claims.get("malformed"):
        return "malformed", YELLOW
    if claims.get("refreshable"):
        return "refreshable", GREEN
    return None


def format_unix_time_compact(value: int | None) -> str:
    if value is None:
        return "-"
    dt = datetime.fromtimestamp(value)
    now = datetime.now()
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    if dt.year == now.year:
        return dt.strftime("%b %d %H:%M")
    return dt.strftime("%Y-%m-%d")


def updated_text(refreshed_at: int | None, error: str | None) -> str:
    """UPDATED cell: when the shown reading was taken, plus the *error* label when the
    latest query failed (`16:05 · ERR 429`, or the label alone with no reading to show)."""
    if error is None:
        return format_unix_time_compact(refreshed_at)
    return error if refreshed_at is None else f"{format_unix_time_compact(refreshed_at)} · {error}"


def format_reset_remaining(value: int | None, *, include_days: bool) -> str:
    """Time remaining until `value` (unix timestamp) resets, e.g. "5h 3m" or
    "1d 3h 5m". Every unit down to minutes is always shown, even when zero."""
    if value is None:
        return "—"
    remaining = max(0, int(value - time.time()))
    minutes_total = remaining // 60
    if include_days:
        days, rest = divmod(minutes_total, 1_440)
        hours, minutes = divmod(rest, 60)
        return f"{days}d {hours}h {minutes}m"
    hours, minutes = divmod(minutes_total, 60)
    return f"{hours}h {minutes}m"


def format_elapsed(
    seconds: int, unit: Callable[[int, str], str] = lambda n, u: f"{n}{u}"
) -> str:
    """A past duration in its two largest units, e.g. "2d 9h", "3h 12m",
    "12m". Unlike :func:`format_reset_remaining`, zero leading units are
    dropped: this reads as "how long ago", not a table column. Under a minute
    it reads "0m" — callers that want nothing there must check first. *unit*
    renders one amount for a unit key ``"d"``/``"h"``/``"m"``, which is how a
    caller localises it (this module stays free of i18n)."""
    minutes_total = max(0, seconds) // 60
    days, rest = divmod(minutes_total, 1_440)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{unit(days, 'd')} {unit(hours, 'h')}"
    if hours:
        return f"{unit(hours, 'h')} {unit(minutes, 'm')}"
    return unit(minutes, "m")


def parse_iso8601(value: object) -> int | None:
    """Epoch seconds for an ISO-8601 stamp (e.g. ``2025-07-20T10:30:00.000Z``), else ``None``.
    A stamp without a UTC offset is read as UTC, not local time."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())


def _upcoming(vouchers: ResetVouchers | None, now: float) -> list[int]:
    """Expiries still in the future, soonest first — a stale or past stamp is not "soonest"."""
    return sorted(ts for ts in (vouchers.expires_at if vouchers else ()) if ts > now)


def format_reset_count(vouchers: ResetVouchers | None) -> str:
    """Vouchers left as a table cell: the number, or ``—`` when unknown."""
    if vouchers is None or vouchers.count is None:
        return "—"
    return str(vouchers.count)


def format_reset_expiry(vouchers: ResetVouchers | None, now: float | None = None) -> str:
    """Time until each voucher expires, soonest first, one per line, e.g.
    ``11d 4h ×2\n18d 2h`` — vouchers that read the same are grouped with a count. ``—`` when unknown or there
    is none. Days-scale, so it reuses :func:`format_elapsed`."""
    now = time.time() if now is None else now
    groups = Counter(format_elapsed(int(ts - now)) for ts in _upcoming(vouchers, now))
    return "\n".join(f"{text} ×{n}" if n > 1 else text for text, n in groups.items()) or "—"


def reset_vouchers_json(vouchers: ResetVouchers | None, now: float | None = None) -> dict[str, object] | None:
    """``--json`` form of :class:`ResetVouchers` (``None`` in, ``None`` out)."""
    if vouchers is None:
        return None
    now = time.time() if now is None else now
    entries = [
        {
            "expires_at": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "expires_at_unix": ts,
            "expires_in_sec": max(0, int(ts - now)),
        }
        for ts in _upcoming(vouchers, now)
    ]
    return {
        "count": vouchers.count,
        "expires_soonest": entries[0]["expires_at"] if entries else None,
        "vouchers": entries,
    }


def format_usage_window(window: UsageWindow | None, window_kind: str, percentage_text: str | None = None) -> str:
    if window is None:
        return "-"
    percent = percentage_text or f"{window.percentage}%"
    remaining = format_reset_remaining(window.reset_time, include_days=window_kind != "5h")
    return f"{percent} · {remaining}"


def no_quota_json_entries(profiles: list[Path], active: Path | None) -> list[dict[str, object]]:
    """``--json`` entries for a provider with no quota API at all (vibe, or
    grok/copilot when their lookup fails): every profile gets ``usage: null``
    and ``no_quota_api: true`` rather than silently omitting the field. Shared
    so those providers' JSON shape can't drift apart — see
    :func:`usage_window_to_json` for the quota-API side."""
    return [
        {"name": path.stem, "active": path == active, "usage": None, "no_quota_api": True}
        for path in profiles
    ]


def usage_window_to_json(window: UsageWindow | None) -> dict[str, int | None] | None:
    """Plain-dict form of one usage window for ``--json`` output: percent used,
    percent remaining, the raw reset epoch, and the window length — no ANSI, no
    formatting. Shared by every provider whose quota API backs onto
    :class:`UsageWindow` (codex/claude/agy/grok/copilot); vibe, which has no
    quota API, sets ``no_quota_api`` instead."""
    if window is None:
        return None
    return {
        "percent": window.percentage,
        "remaining_percent": 100 - window.percentage,
        "reset_time": window.reset_time,
        "window_minutes": window.window_minutes,
    }


def _format_error(error: str) -> str:
    if error == "re-login required":
        return "RELOGIN"
    if error.startswith("HTTP "):
        return "ERR " + error.split()[1]
    if error == "network error":
        return "ERR network"
    if error in ("missing access token", "unreadable auth"):
        return "ERR auth"
    return "ERR usage"


def format_refreshed_at(snapshot: UsageSnapshot) -> str:
    return updated_text(snapshot.refreshed_at, _format_error(snapshot.error) if snapshot.error else None)


def _window(data: JsonDict | None) -> UsageWindow | None:
    if data is None:
        return None

    used_percent = _number_field(data, "used_percent")
    if used_percent is None:
        return None

    used = _clamp_percent(used_percent)
    seconds = _number_field(data, "limit_window_seconds")
    reset_at = _number_field(data, "reset_at")
    reset_after = _number_field(data, "reset_after_seconds")
    reset_time = reset_at
    if reset_time is None and reset_after is not None and reset_after >= 0:
        reset_time = int(time.time()) + reset_after

    window_minutes = None
    if seconds is not None and seconds > 0:
        window_minutes = (seconds + 59) // 60

    return UsageWindow(
        percentage=used,
        reset_time=reset_time,
        window_minutes=window_minutes,
    )


_HOURLY_MAX_MINUTES: Final = 24 * 60


def _classify_window(window: UsageWindow | None, *, positional_slot: str) -> str | None:
    """Return "hourly" or "weekly" for `window` based on its parsed duration.
    The usage API does not guarantee primary_window is the hourly one, so
    duration classifies it; only when the duration is unknown do we fall back
    to the API's positional assumption (primary=hourly, secondary=weekly)."""
    if window is None:
        return None
    if window.window_minutes is None:
        return positional_slot
    return "hourly" if window.window_minutes <= _HOURLY_MAX_MINUTES else "weekly"


def _snapshot(payload: JsonDict) -> UsageSnapshot:
    rate_limit = _dict_field(payload, "rate_limit")
    primary = _window(_dict_field(rate_limit, "primary_window") if rate_limit else None)
    secondary = _window(_dict_field(rate_limit, "secondary_window") if rate_limit else None)

    hourly: UsageWindow | None = None
    weekly: UsageWindow | None = None
    primary_slot = _classify_window(primary, positional_slot="hourly")
    secondary_slot = _classify_window(secondary, positional_slot="weekly")
    if primary and secondary and primary_slot == secondary_slot:
        # Two long windows (e.g. weekly + monthly) still occupy distinct slots.
        hourly, weekly = primary, secondary
        if primary.window_minutes and secondary.window_minutes and primary.window_minutes > secondary.window_minutes:
            hourly, weekly = secondary, primary
    else:
        for window, slot in ((primary, primary_slot), (secondary, secondary_slot)):
            if slot == "hourly":
                hourly = window
            elif slot == "weekly":
                weekly = window

    credits = _dict_field(payload, "rate_limit_reset_credits")
    count = _number_field(credits, "available_count") if credits else None
    return UsageSnapshot(
        hourly=hourly,
        weekly=weekly,
        refreshed_at=int(time.time()),
        error=None,
        reset_vouchers=ResetVouchers(count=None if count is None else max(0, count)),
        plan=_str_field(payload, "plan_type"),
    )


def fetch_usage(auth: Path | JsonDict | None) -> UsageSnapshot:
    """Codex usage for *auth*: an auth-JSON path, or an already-loaded auth dict
    (a saved profile whose tokens live in the OS credential store)."""
    if not isinstance(auth, dict):
        auth = _load_json(auth) if auth is not None else None
    if auth is None:
        return UsageSnapshot(hourly=None, weekly=None, refreshed_at=None, error="unreadable auth")

    access_token = _access_token(auth)
    if access_token is None:
        return UsageSnapshot(hourly=None, weekly=None, refreshed_at=None, error="missing access token")

    result = _request_usage(access_token, _account_id(auth, access_token))
    if isinstance(result, str):
        return UsageSnapshot(hourly=None, weekly=None, refreshed_at=None, error=result)
    return _snapshot(result)


def fetch_reset_credit_expiries(auth: Path | JsonDict | None) -> tuple[int, ...] | None:
    """Unix expiries (soonest first) of the Codex reset vouchers still ``available``.

    Opt-in and separate from :func:`fetch_usage` on purpose: it is one extra GET, so only
    the list/usage display asks for it (via :func:`with_reset_expiries`) — never the
    autoswitch probe, timer or quota_reset that share ``fetch_usage``. Read-only GET of
    :data:`RESET_CREDITS_URL`; short timeout; any failure returns ``None`` (unknown)."""
    if not isinstance(auth, dict):
        auth = _load_json(auth) if auth is not None else None
    access_token = _access_token(auth) if auth else None
    if access_token is None:
        return None
    result = _request_json(
        RESET_CREDITS_URL,
        access_token,
        _account_id(auth, access_token),
        timeout=_RESET_CREDITS_TIMEOUT,
        label="reset-credits endpoint",
    )
    credits = result.get("credits") if isinstance(result, dict) else None
    if not isinstance(credits, list):
        return None
    stamps = (
        parse_iso8601(item.get("expires_at"))
        for item in credits
        if isinstance(item, dict) and item.get("status") == "available"
    )
    now = time.time()
    return tuple(sorted(ts for ts in stamps if ts is not None and ts > now))


def with_reset_expiries(snapshot: UsageSnapshot, auth: Path | JsonDict | None) -> UsageSnapshot:
    """*snapshot* with voucher expiries filled in — fetched only when it reports
    vouchers left (``count`` > 0), so accounts with none cost no extra request. Skipped
    (count kept, no expiries) when :data:`SKIP_RESET_EXPIRY_ENV` is set."""
    count = snapshot.reset_vouchers.count
    if not count or os.environ.get(SKIP_RESET_EXPIRY_ENV):
        return snapshot
    expiries = fetch_reset_credit_expiries(auth)
    if expiries is None:
        return snapshot
    return replace(snapshot, reset_vouchers=ResetVouchers(count=count, expires_at=expiries))
