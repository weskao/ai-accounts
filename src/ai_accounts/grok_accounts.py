from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import autoswitch, grok_usage, i18n, profile_secrets, usage_cache
from . import config_menu as cm
from ._present import (
    accounts_table,
    choose_and_run,
    format_help,
    ok,
    panel,
    success_panel,
    usage_color,
)
from ._utils import (
    BOLD,
    DIM,
    GREEN,
    RED,
    RESET,
    YELLOW,
    Spinner,
    email_local_part,
    fetch_parallel,
    has_control_chars,
    log_red,
    log_unknown_command,
    log_yellow,
    normalize_command_argv,
    oauth_token_refresh,
    plan_tier_color,
    quiet_keyboard_interrupt,
    resolve_account_dir,
)
from .usage_format import (
    UsageWindow,
    format_usage_window,
    json_empty_list,
    print_no_active_account,
    state_cells,
    usage_window_to_json,
)

JsonDict = dict[str, Any]

HELP = """grok-accounts — manage multiple Grok Build CLI login profiles

USAGE
  grok-accounts who                   Show the current logged-in Grok account
  grok-accounts current               Alias for `who`
  grok-accounts save [<name>]         Save the current login; no name = derive from email
  grok-accounts list [--json]         List saved profiles with SuperGrok plan and
                                       weekly/Grok Build usage; --json prints one JSON
                                       array instead of the table (degrades to
                                       usage: null, no_quota_api: true if the CLI
                                       billing endpoint is unreachable)
  grok-accounts usage [--json]        Show only the active account (plan & weekly
                                       usage); --json prints one JSON array instead of
                                       the table
  grok-accounts switch [<name>]       Switch by name; no name = interactive picker
  grok-accounts remove [<name>]       Delete a saved profile; no name = interactive picker
  grok-accounts refresh [<name>]      Renew the active/named session's token
  grok-accounts refresh --all         Renew every saved profile's token
  grok-accounts sync                  Copy the active auth back to its matching profile
  grok-accounts autoswitch            Switch away from the active profile if its weekly
                                       quota is past the threshold
  grok-accounts login-switch <name>   Fresh Grok OAuth login + save as <name>
  grok-accounts config                Interactive config menu shared by every ai-accounts CLI
  grok-accounts config get [key]      Print the shared auto-switch config (or one key)
  grok-accounts config set <k> <v>    Set one shared config key (rejects unknown keys)
  grok-accounts update | --update     Update to the latest release (no prompts)
  grok-accounts -h | --help | help    Show this help

EXAMPLES
  grok-accounts login-switch personal
  grok-accounts login-switch work
  grok-accounts list
  grok-accounts switch
  grok-accounts switch personal
  grok-accounts refresh --all
  grok-accounts who

MODEL
  grok-4.5 (flagship, 500k context) — agentic tool calling, minimal
  hallucinations, configurable reasoning; xAI's pick for code and everything
  else. API: $2.00 / 1M input tokens, $6.00 / 1M output tokens.
  Consumer plans: Free ($0/mo), SuperGrok ($30/mo, unlocks Grok 4.5 + higher
  limits), SuperGrok Plus, SuperGrok Heavy. Grok Build CLI docs: docs.x.ai/build/

Profiles live under ~/.ai-accounts/grok/accounts/<name>.json (override with
$GROK_ACCOUNT_DIR). Treat that directory as sensitive — a profile's OAuth
tokens live in the OS credential store when one is available, or inline as a
plaintext fallback otherwise. `refresh` performs a standard OIDC refresh
grant against the token endpoint discovered from the credential's own
issuer — nothing is hardcoded. It
falls back to running `grok models` (letting the official CLI rotate the
credential) when that grant needs a client secret ai-accounts does not hold.
`switch` copies the live auth file back into the account being left (x.ai
revokes a refresh token when it rotates it), then refreshes the restored
access token in place when it is expired or within 5 minutes of expiring.
"""


def _grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))


def _auth_file() -> Path:
    return Path(os.environ.get("GROK_AUTH_JSON", str(_grok_home() / "auth.json")))


def _store_paths() -> tuple[str, Path, Path]:
    """(env override, default, legacy) of the profile store; also read by migrations."""
    return (
        "GROK_ACCOUNT_DIR",
        Path.home() / ".ai-accounts" / "grok" / "accounts",
        _grok_home() / "accounts",
    )


def _account_dir() -> Path:
    return resolve_account_dir(*_store_paths())


def _profile_file(name: str) -> Path | None:
    if has_control_chars(name):
        log_red("❌ Profile name contains invalid characters (control characters)")
        return None
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
    if not safe:
        log_red("❌ Profile name cannot be empty")
        return None
    return _account_dir() / f"{safe}.json"


def _marker_file() -> Path:
    return _account_dir() / ".current-profile"


def _read_json(path: Path) -> JsonDict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) and value else None


def _write_json(path: Path, payload: JsonDict) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            temporary = Path(handle.name)
        temporary.chmod(0o600)
        temporary.replace(path)
        path.chmod(0o600)
        return True
    except OSError as exc:
        log_red(f"❌ Could not write {path}: {exc}")
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        return False


def _set_marker(profile: Path) -> None:
    marker = _marker_file()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(profile.stem, encoding="utf-8")
    marker.chmod(0o600)


def _record_key(payload: JsonDict) -> str | None:
    """The one key in *payload* whose value looks like a Grok OAuth record
    (``auth_mode``/``refresh_token``/``email``) — dynamic because it is the
    issuer's own key (e.g. ``"https://auth.x.ai::client"``), never a name we
    pick ourselves."""
    for key, value in payload.items():
        if isinstance(value, dict) and (
            value.get("auth_mode") == "oauth"
            or "refresh_token" in value
            or "email" in value
        ):
            return key
    return None


def _record(payload: JsonDict) -> JsonDict | None:
    key = _record_key(payload)
    return payload[key] if key is not None else None


_RECORD_KEY_FIELD = "_record_key"


def _flatten(payload: JsonDict) -> JsonDict:
    """Reshape for on-disk storage: the OIDC record's own fields promoted to
    the top level under single-segment names, so profile_secrets' dotted-field
    split can address them — the record's real key (e.g.
    ``"https://auth.x.ai::client"``) contains literal dots and can't be a path
    segment itself. Idempotent: a payload with no record (already flat, or
    malformed) comes back unchanged."""
    key = _record_key(payload)
    if key is None:
        return dict(payload)
    flat = {k: v for k, v in payload.items() if k != key}
    flat.update(payload[key])
    flat[_RECORD_KEY_FIELD] = key
    return flat


def _unflatten(flat: JsonDict) -> JsonDict:
    """Reverse of `_flatten`: restore the dynamic top-level key."""
    data = dict(flat)
    key = data.pop(_RECORD_KEY_FIELD, None)
    return {key: data} if key is not None else data


def _load_profile_metadata(path: Path) -> JsonDict | None:
    """Metadata-only profile read (email/plan/expiry/identity) — never
    touches the secret store. Safe for active-profile matching and listings
    that don't need the token itself."""
    meta = profile_secrets.load_metadata(path)
    return _unflatten(meta) if isinstance(meta, dict) else None


def _load_profile(path: Path) -> JsonDict | None:
    """Read a saved profile, auto-migrating a legacy nested/plaintext shape.

    A pre-migration file is nested (`_record()`'s own vendor shape); its
    record key can itself contain literal dots, so it is reshaped flat once
    before profile_secrets' dotted-field split runs — which then migrates any
    still-inline secret into the store on this same call."""
    raw = profile_secrets.load_metadata(path)
    if raw is None:
        return None
    flat = _flatten(raw)
    if flat != raw:
        _write_json(path, flat)
    merged = profile_secrets.load(path, "grok", _SECRET_FIELDS)
    return _unflatten(merged) if merged is not None else None


def _save_profile(path: Path, payload: JsonDict) -> bool:
    """Write *payload* (nested OIDC shape): secrets to the store, the rest to
    *path*. A store-unavailable fallback to plaintext (inside
    `profile_secrets.save`) is not a failure — only an `OSError` writing the
    file itself is."""
    try:
        profile_secrets.save(path, "grok", _flatten(payload), _SECRET_FIELDS)
        return True
    except OSError as exc:
        log_red(f"❌ Could not write {path}: {exc}")
        return False


def _claims(payload: JsonDict | None) -> JsonDict:
    if not payload:
        return {}
    record = _record(payload)
    if record is None:
        # The file parses as JSON but none of its values look like a Grok
        # OAuth record (auth_mode/refresh_token/email) — e.g. an Antigravity
        # credential misfiled into this dir. Distinct from "no file at all"
        # so callers can report it as malformed rather than as expired/blank.
        return {"malformed": True}
    return {
        "email": str(record.get("email") or "—"),
        "name": str(record.get("first_name") or "").strip(),
        "principal_id": str(record.get("principal_id") or record.get("user_id") or "—"),
        "principal_type": str(record.get("principal_type") or "—"),
        "team_id": str(record.get("team_id") or "—"),
        "created_at": str(record.get("create_time") or ""),
        "expires_at": str(record.get("expires_at") or ""),
        "auth_mode": str(record.get("auth_mode") or "—").upper(),
        # A metadata-only read (`_load_profile_metadata`, never touches the
        # store) strips `refresh_token` for a migrated profile — fall back to
        # the `_secrets` marker's non-secret `has_refresh_token` flag so this
        # still reads "refreshable" instead of "browser login".
        "refreshable": bool(record.get("refresh_token"))
        or bool((record.get(profile_secrets.SECRETS_KEY) or {}).get("has_refresh_token")),
        "retention_opt_out": record.get("coding_data_retention_opt_out"),
        "malformed": False,
    }


def _identity(payload: JsonDict | None) -> tuple[str, str, str]:
    claims = _claims(payload)
    return (
        str(claims.get("principal_id", "")),
        str(claims.get("email", "")),
        str(claims.get("team_id", "")),
    )


def _account_key(payload: JsonDict | None) -> str | None:
    """The xAI account a profile belongs to (the identity `state_cells` groups by)."""
    principal, email, _team = _identity(payload)
    return principal or email or None


def _access_token(payload: JsonDict | None) -> str | None:
    record = _record(payload) if payload else None
    if record is None:
        return None
    token = record.get("key")
    return token if isinstance(token, str) and token else None


def _active_profile(active: JsonDict | None = None) -> Path | None:
    """Identity (principal/email/team) is metadata, never a secret, so this
    matches against `_load_profile_metadata` — zero secret-store reads."""
    active = active if active is not None else _read_json(_auth_file())
    if active is None:
        return None
    marker = _marker_file()
    try:
        marked = _profile_file(marker.read_text(encoding="utf-8").strip())
    except OSError:
        marked = None
    if marked is not None and _identity(_load_profile_metadata(marked)) == _identity(active):
        return marked
    identity = _identity(active)
    if "—" in identity or not any(identity):
        return None
    matches = [
        path
        for path in _account_dir().glob("*.json")
        if _identity(_load_profile_metadata(path)) == identity
    ]
    return matches[0] if len(matches) == 1 else None


def _expiry_status(claims: JsonDict) -> tuple[str, str]:
    """(display text, color) for the access token's own expiry, used by `who`.

    x.ai access tokens last about an hour. List does not print this: a saved
    profile is normally past that hour, and switch renews it. Malformed
    records stay distinct from a real expiry.
    """
    if claims.get("malformed"):
        return "malformed", YELLOW
    value = str(claims.get("expires_at") or "")
    if not value:
        return "—", DIM
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value[:19], DIM
    seconds = (when - datetime.now(timezone.utc)).total_seconds()
    if seconds < 0:
        return "EXPIRED", RED
    if seconds < 60 * 60:
        return "<1h", YELLOW
    if seconds < 24 * 60 * 60:
        hours, remainder = divmod(int(seconds), 60 * 60)
        return f"{hours}h {remainder // 60:02d}m", YELLOW
    return when.astimezone().strftime("%b %d %H:%M"), GREEN


def _short_id(value: object) -> str:
    if not value or value == "—":
        return f"{DIM}—{RESET}"
    text = str(value)
    return f"{text[:8]}…{text[-4:]}" if len(text) > 16 else text


def _identity_label(claims: JsonDict) -> str | None:
    """DIM sublabel for the interactive picker — None when the profile has no
    readable email (matches choose_profile's "sublabel None is acceptable")."""
    email = claims.get("email")
    if not email or email == "—":
        return None
    name = claims.get("name")
    return f"{name} <{email}>" if name else email


def _claims_lines(
    claims: JsonDict,
    profile: Path | None,
    usage: grok_usage.UsageSnapshot | None = None,
) -> list[str]:
    if not claims:
        return [f"{YELLOW}No readable account claims found.{RESET}"]
    if claims.get("malformed"):
        return [
            f"{YELLOW}Malformed credential file — not a recognizable Grok "
            f"OAuth record.{RESET}",
            f"{DIM}Profile{RESET}       : {profile.stem if profile else 'untracked'}",
        ]
    name = claims["name"]
    account = f"{name} <{claims['email']}>" if name else claims["email"]
    session = f"{GREEN}refreshable{RESET}" if claims["refreshable"] else "browser login"
    expires_text, expires_color = _expiry_status(claims)
    lines = [
        f"{BOLD}Account{RESET}       : {account}",
        f"{DIM}Plan{RESET}          : {_plan_cell(usage.plan if usage else None)}",
        f"{DIM}Principal{RESET}     : {claims['principal_id']}",
        f"{DIM}Team{RESET}          : {claims['team_id']}",
        f"{DIM}Session{RESET}       : {session}",
        f"{DIM}Expires{RESET}       : {expires_color}{expires_text}{RESET}",
        f"{DIM}Profile{RESET}       : {profile.stem if profile else 'untracked'}",
    ]
    return lines


def cmd_who() -> int:
    payload = _read_json(_auth_file())
    claims = _claims(payload) if payload else {}
    profile = _active_profile(payload) if payload else None
    usage = grok_usage.fetch_usage(_access_token(payload)) if payload else grok_usage.empty_usage()

    if claims:
        status_lines = [
            f"{GREEN}Logged in through Grok Build CLI{RESET}",
            f"{DIM}Active account{RESET}: {claims.get('email') or '—'}",
        ]
    else:
        status_lines = [
            f"{RED}Not logged in{RESET}  {DIM}(run `grok login --oauth`){RESET}"
        ]
    panel("Grok Login Status", status_lines)

    print()
    panel("Current Auth Claims", _claims_lines(claims, profile, usage))
    return 0 if claims else 1


def cmd_save(name: str | None = None) -> int:
    payload = _read_json(_auth_file())
    claims = _claims(payload)
    if name is None:
        email = claims.get("email")
        if not email or email == "—":
            log_red("❌ No valid Grok OAuth login found. Run: grok login --oauth")
            return 1
        name = email_local_part(str(email))
    profile = _profile_file(name)
    if profile is None or payload is None or not claims:
        log_red("❌ No valid Grok OAuth login found. Run: grok login --oauth")
        return 1
    if not _save_profile(profile, payload):
        return 1
    _set_marker(profile)
    success_panel(
        "Saved Grok profile",
        profile.stem,
        _claims_lines(claims, profile),
        title=f"Profile: {profile.stem}",
        details=(f"→ {profile}",),
    )
    return 0


def _plan_cell(plan: str | None) -> str:
    """Colored PLAN column. Free stays uncolored; every paid SuperGrok tier
    gets the same top accent (Plus/Heavy share the SuperGrok prefix, so a
    ranked palette would mis-color them)."""
    if not plan:
        return f"{DIM}—{RESET}"
    if plan.lower() == "free":
        return plan
    return f"{plan_tier_color(plan)}{plan}{RESET}"


def _usage_cell(window) -> str:
    if window is None:
        return f"{DIM}—{RESET}"
    percent = f"{usage_color(window.percentage)}{window.percentage}%{RESET}"
    return format_usage_window(window, "1w", percent)


def _has_quota(usage: grok_usage.UsageSnapshot) -> bool:
    return usage.weekly is not None or usage.build is not None


def _fetch_profile(path: Path) -> tuple[JsonDict | None, grok_usage.UsageSnapshot]:
    payload = _load_profile(path)
    return payload, grok_usage.fetch_usage(_access_token(payload))


_TABLE_COLUMNS = [
    ("PROFILE", "profile"),
    ("ACCOUNT", "account"),
    ("PLAN", "plan"),
    ("ID", "id"),
    ("1W USED", "usage_1w"),
    ("BUILD USED", "usage_build"),
    ("UPDATED", "usage_updated"),
    ("STATE", "state"),
]


def cmd_list(
    *, only_active: bool = False, json_output: bool = False, fetch_usage: bool = True
) -> int:
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    if not profiles:
        if json_empty_list(json_output):
            return 0
        log_yellow("⚠️  No saved Grok profiles.")
        print(
            f"{DIM}   Add one with: grok-accounts save <profile_name>{RESET}",
            file=sys.stderr,
        )
        return 0
    active = _active_profile()
    if only_active:
        if active is None:
            if json_empty_list(json_output):
                return 0
            print_no_active_account("Grok", "grok-accounts")
            return 0
        profiles = [active]

    empty = grok_usage.empty_usage()
    if fetch_usage:
        spinner = Spinner("Fetching Grok quota…")
        with spinner:
            readings = fetch_parallel(
                profiles,
                _fetch_profile,
                spinner,
                "Fetching Grok quota…",
                labels=[path.stem for path in profiles],
            )
    else:
        readings = [(_load_profile_metadata(path), empty) for path in profiles]
    last = usage_cache.with_last_readings(
        "grok", [(path, _account_key(payload), usage) for path, (payload, usage) in zip(profiles, readings)]
    )
    # --json stays live-only: quota_reset compares its readings to detect a reset.
    if not json_output:
        readings = [(payload, usage) for (payload, _live), usage in zip(readings, last)]

    if json_output:
        entries = []
        for path, (_payload, usage) in zip(profiles, readings):
            if _has_quota(usage):
                entries.append(
                    {
                        "name": path.stem,
                        "active": path == active,
                        "plan": usage.plan,
                        "usage": {
                            "weekly": usage_window_to_json(usage.weekly),
                            "build": usage_window_to_json(usage.build),
                            "plan": usage.plan,
                            "subscription_tier": usage.subscription_tier,
                            "refreshed_at": usage.refreshed_at,
                            "error": usage.error,
                        },
                        "no_quota_api": False,
                    }
                )
            else:
                entries.append(
                    {
                        "name": path.stem,
                        "active": path == active,
                        "usage": None,
                        "no_quota_api": True,
                    }
                )
        print(json.dumps(entries))
        return 0

    states = state_cells([(path, _account_key(payload)) for path, (payload, _u) in zip(profiles, readings)], {active})
    rows = []
    for path, (payload, usage), state in zip(profiles, readings, states):
        claims = _claims(payload)
        malformed = claims.get("malformed")
        account = f"{YELLOW}malformed{RESET}" if malformed else claims.get("email", "unreadable")
        if not malformed and claims.get("name"):
            account = f"{claims['name']} <{account}>"
        is_active = path == active
        rows.append(
            {
                "profile": f"{GREEN}{BOLD}{path.stem}{RESET}" if is_active else path.stem,
                "account": account,
                "plan": _plan_cell(usage.plan),
                "id": _short_id(claims.get("principal_id")),
                "usage_1w": _usage_cell(usage.weekly),
                "usage_build": _usage_cell(usage.build),
                "usage_updated": grok_usage.format_refreshed_at(usage),
                "state": state,
            }
        )
    if only_active:
        print(f"{BOLD}Current Grok account{RESET}")
    else:
        print(f"{BOLD}Saved Grok profiles{RESET}  {DIM}({len(rows)}){RESET}")
    accounts_table(rows, _TABLE_COLUMNS, align_keys=("usage_1w", "usage_build"))
    return 0


def _backup_active() -> bool:
    """Back up the current auth file before switching. Always succeeds — the
    return value from ``profile_secrets.backup`` says *where* it landed
    (store vs. plaintext fallback), not whether it worked."""
    active = _read_json(_auth_file())
    if active is None:
        return True
    profile_secrets.backup("grok", json.dumps(active))
    return True


def _fold_active_into_profile(profile: Path) -> bool:
    """Copy the live auth file into its own saved profile. No network.

    x.ai rotates the refresh token on every grant and revokes the previous
    one. The Grok CLI writes that rotation only to the live auth file, so
    leaving the account without this copy saves a spent refresh token and
    the next switch back cannot renew. Returns False only when the copy
    itself could not be written — the caller must not then overwrite the
    live file, or the only good token is gone.
    """
    live = _read_json(_auth_file())
    if live is None or not _claims(live) or _claims(live).get("malformed"):
        return True
    saved = _load_profile_metadata(profile)
    if saved is not None and _identity(saved) != _identity(live):
        log_yellow(
            f"⚠️  Not syncing active auth into {profile.name}: it belongs to a different account."
        )
        return True
    return _save_profile(profile, live)


def cmd_switch(name: str) -> int:
    profile = _profile_file(name)
    if profile is None:
        return 1
    live_before = _read_json(_auth_file())
    # Fold before loading the target: Grok rotates its OAuth refresh token.
    outgoing = _active_profile()
    if outgoing is not None and not _fold_active_into_profile(outgoing):
        return 1
    payload = _load_profile(profile)
    if payload is None or not _claims(payload):
        log_red(f"❌ Profile is unreadable or missing: {name}")
        return 1

    # Renew a parked account before publishing it as Grok's live auth.
    # Transient and revoked failures both leave the current login untouched.
    if _token_expired_or_soon(_claims(payload)):
        updated, error = _direct_refresh(payload)
        if updated is None:
            log_yellow(f"⚠️  Switch cancelled ({error}); current Grok login was preserved.")
            if _is_revoked_error(error):
                log_yellow(f"   Re-login with: grok-accounts login-switch {name}")
            return 1
        payload = updated
        if not _save_profile(profile, payload):
            return 1

    if _read_json(_auth_file()) != live_before:
        log_yellow("⚠️  Grok changed its login during the switch; retry.")
        return 1
    if not _backup_active():
        return 1
    if not _write_json(_auth_file(), payload):
        return 1
    _set_marker(profile)
    ok("Switched Grok profile to", profile.stem)
    print(f"{DIM}   Grok Build CLI will use this account on its next launch.{RESET}")
    print()
    return cmd_who()


def _pick(action: Callable[[str], int], verb: str) -> int:
    """Shared switch/remove picker: both commands render the same rows."""
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    if not profiles:
        log_yellow("⚠️  No saved Grok profiles.")
        return 1
    return choose_and_run(
        "a Grok",
        [
            (profile.stem, _identity_label(_claims(_load_profile_metadata(profile))))
            for profile in profiles
        ],
        action,
        cancel_message=f"{verb.capitalize()} cancelled.",
        active=p.stem if (p := _active_profile()) else None,
    )


def cmd_switch_interactive() -> int:
    return _pick(cmd_switch, "switch")


def cmd_remove(name: str) -> int:
    profile = _profile_file(name)
    if profile is None:
        return 1
    if not profile.is_file():
        log_red(f"❌ Profile not found: {name}")
        return 1
    try:
        profile_secrets.delete(profile, "grok")
    except OSError as exc:
        log_red(f"❌ Could not remove profile: {exc}")
        return 1
    if _active_profile() is None:
        _marker_file().unlink(missing_ok=True)
    ok("Removed Grok profile", profile.stem, bold=False)
    return 0


def cmd_remove_interactive() -> int:
    return _pick(cmd_remove, "remove")


# ── direct OIDC refresh ──────────────────────────────────────────────────────

# x.ai access tokens live ~1h, so the proactive window is minutes — not the 24h
# codex uses for its 240h token.
_REFRESH_SKEW_SECONDS = 300

# The Grok CLI keeps the access token under "key". Only fields the record
# already carries are ever rewritten, so an unfamiliar credential shape falls
# back to the vendor CLI instead of getting an invented field.
_ACCESS_TOKEN_FIELDS = ("key", "access_token")

# profile_secrets' secret_fields for a flattened profile: refresh token first
# (it is the fingerprint's identity-bearing field), then the access-token
# field(s) the record actually carries.
_SECRET_FIELDS = ("refresh_token",) + _ACCESS_TOKEN_FIELDS

_TOKEN_ENDPOINTS: dict[str, str] = {}


def _token_endpoint(issuer: str) -> str | None:
    """Discover the OIDC token endpoint for `issuer`, cached per process.

    Nothing is hardcoded: the issuer comes out of the credential itself, and
    `<issuer>/.well-known/openid-configuration` names the endpoint.
    """
    if issuer in _TOKEN_ENDPOINTS:
        return _TOKEN_ENDPOINTS[issuer]
    import urllib.request  # keeps http.client/ssl off the import path
    from urllib.parse import urlparse

    # Validate issuer is HTTPS
    if not issuer.startswith("https://"):
        return None

    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    try:
        with urllib.request.urlopen(url, timeout=15) as response:
            document = json.loads(response.read().decode("utf-8"))
    except Exception:
        return None
    endpoint = document.get("token_endpoint") if isinstance(document, dict) else None
    if not isinstance(endpoint, str) or not endpoint:
        return None

    # Validate discovered endpoint's netloc matches issuer's netloc
    issuer_netloc = urlparse(issuer).netloc
    endpoint_netloc = urlparse(endpoint).netloc
    if endpoint_netloc != issuer_netloc:
        return None

    _TOKEN_ENDPOINTS[issuer] = endpoint
    return endpoint


def _http_error_message(code: int, body: str) -> str:
    """Grok's classifier for the shared refresh helper. Three outcomes, kept
    deliberately distinct: "revoked:" (only a browser login helps),
    "client-auth:" (this OIDC client wants a secret we do not have — fall back
    to the vendor CLI, which holds one) and everything else (transient)."""
    error = ""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            error = str(parsed.get("error") or "")
    except ValueError:
        pass
    if error == "invalid_grant":
        return "revoked: refresh token rejected (invalid_grant)"
    if error in ("invalid_client", "unauthorized_client"):
        return f"client-auth: token endpoint requires client authentication ({error})"
    if code == 401 and not error:
        return "client-auth: token endpoint returned HTTP 401 with no OAuth error"
    return f"HTTP {code} from token endpoint{f' ({error})' if error else ''}"


def _is_revoked_error(error: str | None) -> bool:
    """The refresh token itself is dead — a fresh login is the only fix."""
    return (error or "").startswith("revoked")


def _needs_client_secret(error: str | None) -> bool:
    """Not a revocation and not a hiccup: the client must authenticate, and no
    secret is available to us. The vendor CLI has one — hand off to it."""
    return (error or "").startswith("client-auth")


def _oidc_refresh(record: JsonDict) -> tuple[JsonDict | None, str | None]:
    """Standard OIDC refresh grant against the endpoint discovered from the
    record's own issuer, attempted *without* a client secret (public/PKCE
    clients need none). (response, None) on success, (None, error) otherwise —
    never raises, never logs a token."""
    refresh_token = record.get("refresh_token")
    issuer = str(record.get("oidc_issuer") or "")
    client_id = str(record.get("oidc_client_id") or "")
    if not isinstance(refresh_token, str) or not refresh_token:
        return None, "unsupported: credential carries no refresh token"
    if not issuer or not client_id:
        return None, "unsupported: credential carries no OIDC issuer/client id"
    endpoint = _token_endpoint(issuer)
    if endpoint is None:
        return None, "discovery failed: no token_endpoint for this issuer"
    return oauth_token_refresh(
        endpoint,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
        form_encoded=True,
        headers={"Accept": "application/json"},
        http_error=_http_error_message,
    )


def _apply_refreshed(payload: JsonDict, refreshed: JsonDict) -> JsonDict | None:
    """Merge a token response into a copy of the credential payload, or None
    when the record has no access-token field to update."""
    updated = copy.deepcopy(payload)
    record = _record(updated)
    access = refreshed.get("access_token")
    if record is None or not isinstance(access, str) or not access:
        return None
    fields = [field for field in _ACCESS_TOKEN_FIELDS if field in record]
    if not fields:
        return None
    for field in fields:
        record[field] = access
    rotated = refreshed.get("refresh_token")
    if isinstance(rotated, str) and rotated:
        # Unlike Google's, an OIDC refresh grant may rotate the refresh token —
        # keep the new one when the endpoint sends it, the old one when it does not.
        record["refresh_token"] = rotated
    expires_in = refreshed.get("expires_in")
    if isinstance(expires_in, (int, float)):
        record["expires_at"] = (
            (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in)))
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    return updated


def _direct_refresh(payload: JsonDict) -> tuple[JsonDict | None, str | None]:
    """One HTTPS round trip in place of a CLI launch. Returns the refreshed
    credential payload, or (None, error) for the caller to classify."""
    record = _record(payload)
    if record is None:
        return None, "unsupported: not a recognizable Grok OAuth record"
    refreshed, error = _oidc_refresh(record)
    if refreshed is None:
        return None, error
    updated = _apply_refreshed(payload, refreshed)
    if updated is None:
        return None, "unsupported: no access-token field to update"
    return updated, None


def _token_expired_or_soon(claims: JsonDict) -> bool:
    """True when the access token is gone or inside the skew window. An
    unreadable expiry returns False — no point forcing a call we can't judge."""
    value = str(claims.get("expires_at") or "")
    if not value:
        return False
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - datetime.now(timezone.utc)).total_seconds() < _REFRESH_SKEW_SECONDS


def _recover_switched_auth(profile: Path, name: str) -> int:
    """Refresh a just-restored but (nearly) expired token in place and mirror
    the rotation back into the profile — the self-heal codex/claude already do
    on switch. Only a genuine revocation escalates to a browser login."""
    payload = _read_json(_auth_file())
    if payload is None:
        return 0
    updated, error = _direct_refresh(payload)
    if updated is not None:
        if _write_json(_auth_file(), updated):
            _save_profile(profile, updated)
            print(f"{DIM}   (token was expired — refreshed in place){RESET}")
        return 0
    if _is_revoked_error(error):
        log_yellow(f"⚠️  Saved token for '{name}' is revoked — re-logging in via browser…")
        return cmd_login_switch(name)
    log_yellow(f"⚠️  Could not refresh after switch ({error}); Grok will refresh on next use.")
    return 0


def _run_grok_refresh() -> int:
    executable = shutil.which("grok")
    if executable is None:
        log_red(
            "❌ Grok Build CLI is required. Install it: curl -fsSL https://x.ai/cli/install.sh | bash"
        )
        return 1
    result = subprocess.run([executable, "models"], capture_output=True, text=True)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        log_red(f"❌ Grok could not refresh this session{f': {detail}' if detail else ''}")
        return result.returncode
    return 0


def _refresh_profile(profile: Path) -> int:
    """Direct OIDC refresh first; the `grok models` subprocess only when the
    direct grant cannot resolve it (client secret required, unknown credential
    shape, transient failure). A revoked refresh token stops here — spawning
    the CLI cannot revive it."""
    is_active = _active_profile() == profile
    # x.ai rotates the refresh token on every grant and kills the one it
    # replaced. While a profile is the active login, the Grok CLI's own
    # refreshes rotate ~/.grok/auth.json without touching the saved copy, so
    # the copy is left holding a spent token and refreshing from it returns
    # invalid_grant forever — a live account reported as permanently revoked.
    # `_active_profile` has already matched the auth file's identity to this
    # profile, and the live file is never staler than the copy, so it wins.
    payload = (_read_json(_auth_file()) if is_active else None) or _load_profile(profile)
    if payload is None:
        log_red(f"❌ Profile is unreadable: {profile.stem}")
        return 1
    updated, error = _direct_refresh(payload)
    if updated is not None:
        if not _save_profile(profile, updated):
            return 1
        return 0 if not is_active or _write_json(_auth_file(), updated) else 1
    if _is_revoked_error(error):
        log_red(f"❌ Refresh token revoked for {profile.stem}: {error}")
        log_yellow(f"   Re-login with: grok-accounts login-switch {profile.stem}")
        return 1
    log_yellow(f"⚠️  Direct refresh unavailable for {profile.stem} ({error}) — using the Grok CLI.")
    return _refresh_profile_via_cli(profile, payload if is_active else None)


def _refresh_profile_via_cli(profile: Path, live: JsonDict | None = None) -> int:
    """`live` is the active login's auth when `profile` is the active profile:
    the CLI's rotation then kills its refresh token, so the rotated auth must
    stay live instead of the pre-refresh copy being restored."""
    original = _read_json(_auth_file())
    payload = live or _load_profile(profile)
    if payload is None:
        log_red(f"❌ Profile is unreadable: {profile.stem}")
        return 1
    try:
        if not _write_json(_auth_file(), payload):
            return 1
        status = _run_grok_refresh()
        refreshed = _read_json(_auth_file())
        if status == 0 and refreshed is not None:
            if not _save_profile(profile, refreshed):
                return 1
            if live is not None:
                original = None  # the rotated auth is already live
        return status
    finally:
        if original is not None:
            _write_json(_auth_file(), original)


def _refresh_one_profile(name: str, *, show_summary: bool = True) -> int:
    profile = _profile_file(name)
    if profile is None:
        return 1
    if not profile.is_file():
        log_red(f"❌ Profile not found: {name}")
        return 1

    status = _refresh_profile(profile)
    if status == 0 and show_summary:
        success_panel(
            "Refreshed Grok profile",
            name,
            _claims_lines(_claims(_load_profile(profile)), profile),
            title=f"Profile: {name}",
        )
    return status


def cmd_refresh(target: str | None) -> int:
    if target == "--all":
        profiles = (
            sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
        )
        if not profiles:
            log_yellow("⚠️  No saved Grok profiles.")
            return 0
        failed = []
        for profile in profiles:
            if _refresh_one_profile(profile.stem) != 0:
                failed.append(profile.stem)
        cmd_list()
        if failed:
            log_red(f"❌ Grok refresh failed: {', '.join(failed)}")
            return 1
        ok(f"All {len(profiles)} profile(s) refreshed.")
        return 0
    if target:
        return _refresh_one_profile(target)
    payload = _read_json(_auth_file())
    if payload is None:
        log_red("❌ No Grok login found. Run: grok login --oauth")
        return 1
    updated, error = _direct_refresh(payload)
    if updated is None and _is_revoked_error(error):
        log_red(f"❌ Refresh token revoked for the active Grok auth: {error}")
        log_yellow("   Re-login with: grok-accounts login-switch <name>")
        return 1
    if updated is not None:
        status = 0 if _write_json(_auth_file(), updated) else 1
    else:
        log_yellow(f"⚠️  Direct refresh unavailable ({error}) — using the Grok CLI.")
        status = _run_grok_refresh()
    profile = _active_profile()
    refreshed = _read_json(_auth_file())
    if status != 0:
        return status
    if profile is not None and refreshed is not None:
        _save_profile(profile, refreshed)
        details = (f"(synced back to profile: {profile.stem})",)
    else:
        log_yellow("⚠️  No unambiguous current profile — run: grok-accounts switch <name>")
        details = ()
    success_panel(
        "Refreshed active Grok auth.",
        None,
        _claims_lines(_claims(refreshed), profile),
        title="Current Auth Claims",
        details=details,
    )
    return status


def cmd_sync() -> int:
    payload = _read_json(_auth_file())
    profile = _active_profile(payload)
    if payload is None or profile is None:
        log_yellow("⚠️  No unambiguous current profile — run: grok-accounts switch <name>")
        return 1
    if not _save_profile(profile, payload):
        return 1
    _set_marker(profile)
    success_panel(
        "Synced active auth → profile",
        profile.stem,
        _claims_lines(_claims(payload), profile),
        title=f"Profile: {profile.stem}",
    )
    return 0


def cmd_login_switch(name: str) -> int:
    executable = shutil.which("grok")
    if executable is None:
        log_red(
            "❌ Grok Build CLI is required. Install it: curl -fsSL https://x.ai/cli/install.sh | bash"
        )
        return 1
    subprocess.run([executable, "logout"])
    result = subprocess.run([executable, "login", "--oauth"])
    return cmd_save(name) if result.returncode == 0 else result.returncode


def _autoswitch_probe(name: str, payload: JsonDict | None = None) -> UsageWindow | None:
    """Read the weekly window with the current login or the spare's own token."""
    if payload is None:
        path = _profile_file(name)
        payload = _load_profile(path) if path is not None else None
    usage = grok_usage.fetch_usage(_access_token(payload))
    return None if usage.error else usage.weekly


def _autoswitch_switch(name: str) -> bool:
    return cmd_switch(name) == 0


def _autoswitch_resume() -> bool:
    """Start a NEW grok session continuing the last conversation (`grok
    --continue`, docs/autoswitch-hot-reload-spike.md grok section). Nothing
    running is touched; build_restart only grants this to an interactive run."""
    executable = shutil.which("grok")
    if executable is None:
        log_yellow("⚠️  grok is not on PATH — cannot resume the session automatically.")
        return False
    return subprocess.run([executable, "--continue"]).returncode == 0


def cmd_autoswitch() -> int:
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    live = _read_json(_auth_file())
    active_profile = _active_profile(live) if live is not None else None
    active = active_profile.stem if active_profile is not None else None
    outcome = autoswitch.run_autoswitch(
        "grok",
        [path.stem for path in profiles],
        active,
        lambda name: _autoswitch_probe(name, live if name == active else None),
        _autoswitch_switch,
        # SAFETY: no terminal, no restart — an unattended timer poll spawns nothing.
        autoswitch.build_restart("grok", _autoswitch_resume, interactive=sys.stdout.isatty()),
    )
    if outcome.reason == "disabled":
        log_yellow("⚠️  Auto-switch is disabled (see ~/.ai-accounts/config.json: enabled).")
    elif outcome.reason == "no_active":
        log_yellow("⚠️  No active Grok profile — nothing to auto-switch from.")
    elif outcome.reason == "unknown":
        log_yellow(f"⚠️  Could not determine usage for {outcome.from_profile}.")
    elif outcome.reason == "below_threshold":
        print(f"{outcome.from_profile} is at {outcome.used_pct}% used — below the switch threshold.")
    elif outcome.reason == "no_candidate":
        log_yellow(
            f"⚠️  {outcome.from_profile} is at {outcome.used_pct}% used and no other "
            "Grok account is available to switch to."
        )
    elif outcome.reason == "switch_failed":
        log_red(f"❌ {outcome.error}")
    else:  # "switched"
        ok("Auto-switched Grok account", f"{outcome.from_profile} → {outcome.to_profile}")
        if outcome.restarted is not True:
            log_yellow(
                autoswitch.manual_restart_message(
                    "grok", outcome.from_profile or "?", outcome.to_profile or "?"
                )
            )
    return 1 if outcome.reason == "switch_failed" else 0


@quiet_keyboard_interrupt
def main(argv: list[str] | None = None) -> int:
    argv = normalize_command_argv(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(format_help(i18n.t("help.grok", default=HELP)))
        return 0
    command, *rest = argv
    if command == "config":
        return cm.cmd_config(rest, prog="grok-accounts")
    if command in ("who", "current"):
        return cmd_who()
    if command == "save":
        return cmd_save(rest[0] if rest else None)
    if command == "list":
        return cmd_list(json_output="--json" in rest)
    if command == "usage":
        return cmd_list(only_active=True, json_output="--json" in rest)
    if command == "switch":
        return cmd_switch(rest[0]) if rest else cmd_switch_interactive()
    if command == "remove":
        return cmd_remove(rest[0]) if rest else cmd_remove_interactive()
    if command == "refresh":
        return cmd_refresh(rest[0] if rest else None)
    if command == "sync":
        return cmd_sync()
    if command == "autoswitch":
        return cmd_autoswitch()
    if command == "login-switch":
        if not rest:
            log_red("Usage: grok-accounts login-switch <profile_name>")
            return 1
        return cmd_login_switch(rest[0])
    log_unknown_command(command)
    print(format_help(i18n.t("help.grok", default=HELP)))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
