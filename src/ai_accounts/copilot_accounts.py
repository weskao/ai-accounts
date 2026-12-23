"""Manage multiple GitHub Copilot CLI login profiles.

Structure mirrors ``vibe_accounts`` (the previous provider added): same
subcommand surface, same profile store, same ``--json`` shape.

Where the Copilot CLI keeps its login (verified against a real ``/login`` on
macOS): ``~/.copilot/config.json`` is JSONC — leading ``//`` comment lines,
then JSON — and names the signed-in account under ``lastLoggedInUser``
(``{"host", "login"}``) with no token in it; the OAuth token itself is a
Keychain generic-password item, service ``copilot-cli``, account
``<host>:<login>``. ``switch`` therefore writes that keyring item and points
``lastLoggedInUser`` at the profile. Env-var precedence is verified
(see ``_ENV_VARS``); the remaining unverified pieces (the quota endpoint,
non-macOS stores) still carry an ``# ASSUMPTION:`` comment and fall through
quietly rather than raise.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import autoswitch, copilot_usage, i18n, profile_secrets, usage_cache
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
    keyring_core_read,
    keyring_core_write,
    log_red,
    log_unknown_command,
    log_yellow,
    normalize_command_argv,
    quiet_keyboard_interrupt,
    resolve_account_dir,
)
from .config_schema import mask_secret
from .usage_format import (
    UsageWindow,
    format_usage_window,
    json_empty_list,
    print_no_active_account,
    state_cells,
    usage_window_to_json,
)

JsonDict = dict[str, Any]

HELP = """copilot-accounts — manage multiple GitHub Copilot CLI login profiles

USAGE
  copilot-accounts who                   Show the current logged-in Copilot account
  copilot-accounts current               Alias for `who`
  copilot-accounts save [<name>]         Save the current login; no name = derive from
                                          the GitHub account
  copilot-accounts list [--json]         List profiles, identity and monthly credit balance;
                                          --json prints one JSON array instead of the table
  copilot-accounts usage [--json]        Show only the active account; --json prints
                                          one JSON array instead of the table
  copilot-accounts switch [<name>]       Switch by name; no name = interactive picker
  copilot-accounts remove [<name>]       Delete a saved profile; no name = interactive picker
  copilot-accounts refresh [<name>]      Verify the profile's token is still valid
  copilot-accounts refresh --all         Verify every saved profile's token
  copilot-accounts sync                  Copy the active auth back to its matching profile
  copilot-accounts autoswitch            Switch away from the active profile once its monthly quota is used up
  copilot-accounts login-switch <name>   Fresh Copilot CLI login + save as <name>
  copilot-accounts config                Interactive config menu shared by every ai-accounts CLI
  copilot-accounts config get [key]      Print the shared auto-switch config (or one key)
  copilot-accounts config set <k> <v>    Set one shared config key (rejects unknown keys)
  copilot-accounts update | --update     Update to the latest release (no prompts)
  copilot-accounts -h | --help | help    Show this help

EXAMPLES
  copilot-accounts login-switch personal
  copilot-accounts login-switch work
  copilot-accounts list
  copilot-accounts switch
  copilot-accounts switch personal
  copilot-accounts who

Profiles live under ~/.ai-accounts/copilot/accounts/<name>.json (override with
$COPILOT_ACCOUNT_DIR). Treat that directory as sensitive — a profile's
GitHub tokens live in the OS credential store when one is available, or
inline as a plaintext fallback otherwise.

The signed-in login comes from the Copilot CLI's config.json (~/.copilot, honoring
$XDG_CONFIG_HOME) and its token from the OS keyring (macOS Keychain, Linux Secret
Service, Windows Credential Manager), then config.json's plaintext authTokens, then
$COPILOT_GITHUB_TOKEN / $GH_TOKEN / $GITHUB_TOKEN. `switch` writes the plaintext entry
only when the Copilot CLI already stores tokens that way. An exported token wins over
anything these commands write, so `switch` warns when one is set.
"""


# ── where the Copilot CLI keeps its login ───────────────────────────────────
# Verified against a real `/login` on macOS: the config dir is ~/.copilot
# (COPILOT_HOME / $XDG_CONFIG_HOME override, like most GitHub tooling), its
# config.json is JSONC (leading `//` comment lines) whose `lastLoggedInUser`
# is {"host", "login"} with *no token*, and the token is a Keychain
# generic-password item: service "copilot-cli", account "<host>:<login>".
# Linux/Windows go through the same keyring-core service/user pair (see
# _utils.keyring_core_read). With no credential store — or `storeTokenPlaintext`
# in settings.json — the CLI instead keeps config.json
# authTokens["<host>:<login>"] = {"token": …} (verified with
# `copilot login --with-token`, CLI 1.0.91).

def _copilot_home() -> Path:
    explicit = os.environ.get("COPILOT_HOME")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "copilot"
    return Path.home() / ".copilot"


_CONFIG_FILENAME = "config.json"
_DEFAULT_HOST = "https://github.com"
_KEYCHAIN_SERVICE = "copilot-cli"
# Verified against Copilot CLI 1.0.91 (cached bundle `app.js`: the login flow's
# `["COPILOT_GITHUB_TOKEN","GH_TOKEN","GITHUB_TOKEN"]` list, first non-empty
# wins; the CLI's own help text says "in order of precedence ... takes
# precedence over previously stored credentials"). So an exported token beats
# the keyring login `switch` writes — hence the warning. Exception (Codespaces
# only): the auto-injected GITHUB_TOKEN does not outrank a `/login` account.
_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")

_USER_URL = "https://api.github.com/user"
_API_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "ai-accounts"}


def _store_paths() -> tuple[str, Path, Path]:
    """(env override, default, legacy) of the profile store; also read by migrations."""
    return (
        "COPILOT_ACCOUNT_DIR",
        Path.home() / ".ai-accounts" / "copilot" / "accounts",
        _copilot_home() / "accounts",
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


def _split_jsonc(text: str) -> tuple[str, str]:
    """(header, body): the Copilot CLI's config.json opens with `//` comment
    lines ("This file is managed automatically") that json.loads rejects.
    Split them off so the body parses and the header can be written back."""
    lines = text.splitlines(keepends=True)
    index = 0
    while index < len(lines) and lines[index].lstrip().startswith("//"):
        index += 1
    return "".join(lines[:index]), "".join(lines[index:])


def _read_json(path: Path) -> JsonDict | None:
    try:
        value = json.loads(_split_jsonc(path.read_text(encoding="utf-8"))[1])
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) and value else None


def _write_json(path: Path, payload: JsonDict, *, header: str = "") -> bool:
    """Atomically write `payload`; `header` (the CLI's `//` comment lines) is
    kept verbatim in front so a managed file still looks like its own."""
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
            handle.write(header)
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


def _config_path() -> Path:
    return _copilot_home() / _CONFIG_FILENAME


def _logged_in_user(document: JsonDict | None = None) -> tuple[str, str] | None:
    """(host, login) the CLI is signed in as — config.json's lastLoggedInUser."""
    document = _read_json(_config_path()) if document is None else document
    user = (document or {}).get("lastLoggedInUser")
    if not isinstance(user, dict):
        return None
    host, login = user.get("host"), user.get("login")
    if isinstance(host, str) and host and isinstance(login, str) and login:
        return host, login
    return None


def _keychain_account(host: str, login: str) -> str:
    return f"{host}:{login}"


def _read_keychain_token() -> str | None:
    user = _logged_in_user()
    if user is None:
        return None
    secret = keyring_core_read(_KEYCHAIN_SERVICE, _keychain_account(*user))
    return secret.strip() if secret and secret.strip() else None


def _read_plaintext_token(document: JsonDict | None = None) -> str | None:
    """The signed-in login's token from config.json's plaintext `authTokens`."""
    document = _read_json(_config_path()) if document is None else document
    user = _logged_in_user(document)
    tokens = (document or {}).get("authTokens")
    if user is None or not isinstance(tokens, dict):
        return None
    entry = tokens.get(_keychain_account(*user))
    token = entry.get("token") if isinstance(entry, dict) else None
    return token.strip() if isinstance(token, str) and token.strip() else None


def _plaintext_mode(document: JsonDict) -> bool:
    """Is the CLI already keeping tokens in config.json? Only then may a switch
    write one there — the CLI asks before it falls back to plaintext, and a
    switch must not answer that question for the user."""
    if isinstance(document.get("authTokens"), dict) and document["authTokens"]:
        return True
    settings = _read_json(_copilot_home() / "settings.json") or {}
    return settings.get("storeTokenPlaintext") is True


def _env_token() -> tuple[str, str] | None:
    """(var, token) for the first exported GitHub token, if any."""
    for var in _ENV_VARS:
        token = (os.environ.get(var) or "").strip()
        if token:
            return var, token
    return None


def _read_stored_token() -> str | None:
    return _read_keychain_token() or _read_plaintext_token()


def _read_active() -> str | None:
    """The stored login: the keyring item for config.json's signed-in login,
    then its plaintext `authTokens` entry, then an exported env var as the last
    resort. Deliberately store-first (so `save` captures the login, not a PAT)
    even though the CLI itself prefers an exported env var over the store."""
    from_store = _read_stored_token()
    if from_store:
        return from_store
    env = _env_token()
    return env[1] if env else None


def _active_source() -> str:
    """Where the live token comes from — the one fact that explains a stale switch."""
    user = _logged_in_user()
    if user is not None and _read_keychain_token():
        return f"OS keyring ({_KEYCHAIN_SERVICE} · {_keychain_account(*user)})"
    if user is not None and _read_plaintext_token():
        return f"plaintext {_config_path()} (authTokens · {_keychain_account(*user)})"
    env = _env_token()
    return f"${env[0]}" if env else "—"


def _warn_env_shadow() -> None:
    env = _env_token()
    if env is None:
        return
    log_yellow(f"⚠️  ${env[0]} is exported — the Copilot CLI prefers it over the stored login, so it shadows the account you switch to.")
    print(f"{DIM}   Unset it for these commands to take effect: unset {env[0]}{RESET}", file=sys.stderr)


def _write_active(token: str, host: str, login: str) -> bool:
    """Install a saved profile as the live Copilot credential: its token goes
    into the keyring item the CLI reads for `<host>:<login>`, then config.json's
    `lastLoggedInUser` is pointed at that account (and it is added to
    `loggedInUsers`), keeping the `//` header the CLI writes. When the CLI is
    in plaintext mode the config's `authTokens` entry is written too, so
    whichever store it reads first names the same account."""
    if not token.strip():
        # Never persist an empty secret — an empty keychain item reads back as
        # a successful login and logs the user out of the real one.
        log_red("❌ Refusing to install an empty Copilot token")
        return False
    token = token.strip()

    path = _config_path()
    try:
        header, _ = _split_jsonc(path.read_text(encoding="utf-8"))
    except OSError:
        header = ""
    document = _read_json(path) or {}
    plaintext = _plaintext_mode(document)
    account = _keychain_account(host, login)
    if not keyring_core_write(_KEYCHAIN_SERVICE, account, token) and not plaintext:
        log_red("❌ Could not write the Copilot token to the OS keyring")
        return False
    if plaintext:
        tokens = document.get("authTokens")
        tokens = tokens if isinstance(tokens, dict) else {}
        tokens[account] = {"token": token}
        document["authTokens"] = tokens

    document["lastLoggedInUser"] = {"host": host, "login": login}
    # Keyed on identity only: the CLI tags its entries (`"kind": …`), so the
    # old whole-dict comparison appended a second copy of the same login —
    # collapsing on (host, login) also cleans up copies earlier switches left.
    users: dict[tuple[object, object], JsonDict] = {}
    raw_users = document.get("loggedInUsers")
    for entry in raw_users if isinstance(raw_users, list) else []:
        if isinstance(entry, dict):
            users.setdefault((entry.get("host"), entry.get("login")), entry)
    users.setdefault((host, login), {"host": host, "login": login})
    document["loggedInUsers"] = list(users.values())
    # The env-shadow warning is left to cmd_who, which every switch ends with —
    # warning here too printed it twice for one `switch`.
    return _write_json(path, document, header=header)


# ── GitHub identity ─────────────────────────────────────────────────────────

def _github_request(url: str, token: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={**_API_HEADERS, "Authorization": f"Bearer {token}"},
        method="GET",
    )


def _identity_request(url: str, token: str, *, timeout: float) -> Any:
    try:
        with urllib.request.urlopen(_github_request(url, token), timeout=timeout) as response:
            raw = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return raw


def _token_status(token: str, *, timeout: float = 20) -> str:
    """"valid", "revoked" or "unreachable". Only GitHub's own 401 proves the
    token is dead — a timeout or 5xx says nothing about it, and calling that
    revoked would fire a re-login alert on every network blip."""
    try:
        with urllib.request.urlopen(_github_request(_USER_URL, token), timeout=timeout):
            return "valid"
    except urllib.error.HTTPError as error:
        return "revoked" if error.code == 401 else "unreachable"
    except (urllib.error.URLError, OSError):
        return "unreachable"


def _fetch_identity(token: str, *, timeout: float = 20) -> JsonDict | None:
    """GitHub identity, including a verified primary email when permitted."""
    raw = _identity_request(_USER_URL, token, timeout=timeout)
    if not isinstance(raw, dict):
        return None
    if not raw.get("email"):
        emails = _identity_request(_USER_URL + "/emails", token, timeout=timeout)
        if isinstance(emails, list):
            for email in emails:
                if (isinstance(email, dict) and email.get("primary") is True
                        and email.get("verified") is True and isinstance(email.get("email"), str)):
                    raw["email"] = email["email"]
                    break
    return raw


_SECRET_FIELDS = ("oauth_token",)


def _load_profile(path: Path) -> JsonDict | None:
    return profile_secrets.load(path, "copilot", _SECRET_FIELDS)


def _load_profile_metadata(path: Path) -> JsonDict | None:
    """Metadata-only profile read (host/login/name/email/id) — never touches
    the secret store. Safe for listings and pickers that never show the
    token itself."""
    return profile_secrets.load_metadata(path)


def _save_profile(path: Path, payload: JsonDict) -> bool:
    """True unless the file itself could not be written — a store-unavailable
    fallback to plaintext (inside `profile_secrets.save`) is not a failure."""
    try:
        profile_secrets.save(path, "copilot", payload, _SECRET_FIELDS)
        return True
    except OSError as exc:
        log_red(f"❌ Could not write {path}: {exc}")
        return False


def _profile_fingerprint(path: Path) -> str:
    """The token's fingerprint, without reading it from the secret store —
    from the `_secrets` marker once migrated, else (a legacy plaintext
    profile) from the inline value still in the file."""
    data = _load_profile_metadata(path)
    if not isinstance(data, dict):
        return ""
    marker = data.get(profile_secrets.SECRETS_KEY)
    if isinstance(marker, dict) and marker.get("fingerprint"):
        return marker["fingerprint"]
    token = _token(data)
    return profile_secrets.fingerprint(token) if token else ""


def _token(payload: JsonDict | None) -> str:
    value = (payload or {}).get("oauth_token")
    return value if isinstance(value, str) else ""


def _label(payload: JsonDict | None) -> str:
    payload = payload or {}
    name = payload.get("name") or payload.get("login")
    email = payload.get("email")
    if isinstance(name, str) and name and isinstance(email, str) and email:
        return f"{name} <{email}>"
    for key in ("name", "login", "email"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return "—"


def _account_key(payload: JsonDict | None) -> str | None:
    """The GitHub account a profile belongs to, per host (the identity `state_cells` groups by)."""
    payload = payload or {}
    account = payload.get("id") or payload.get("login")
    return f"{payload.get('host')}:{account}" if account else None


def _claims(payload: JsonDict | None) -> dict[str, str]:
    token = _token(payload)
    if not token:
        return {"account": "—", "token": "—", "token_exists": "no"}
    return {"account": _label(payload), "token": mask_secret(token), "token_exists": "yes"}


def _derived_name(payload: JsonDict) -> str:
    """Profile name for a keyless `save`: the GitHub login, else the email's
    local part, else a stable digest of the token (never a shared label two
    accounts would collide on)."""
    login = payload.get("login")
    if isinstance(login, str) and login:
        return login
    email = payload.get("email")
    if isinstance(email, str) and email:
        return email_local_part(email)
    digest = hashlib.sha256(_token(payload).encode("utf-8")).hexdigest()
    return f"copilot-{digest[:8]}"


def _matching_profile(profiles: list[Path], matches: Callable[[Path], bool]) -> Path | None:
    candidates = [path for path in profiles if matches(path)]
    if not candidates:
        return None
    marker = _marker_file()
    try:
        marked_name = marker.read_text(encoding="utf-8").strip()
    except OSError:
        marked_name = ""
    marked = next((path for path in candidates if path.stem == marked_name), None)
    return marked or (candidates[0] if len(candidates) == 1 else None)


def _active_profile(token: str | None = None) -> Path | None:
    """Matches by fingerprint (never the raw token) so picking the active
    profile out of N candidates never touches the secret store."""
    token = token if token is not None else _read_active()
    if not token:
        return None
    fingerprint = profile_secrets.fingerprint(token)
    return _matching_profile(
        _profiles(),
        lambda path: _profile_fingerprint(path) == fingerprint,
    )


def _listed_active_profile(profiles: list[Path]) -> Path | None:
    """Active profile for read-only listings, without unlocking the keychain."""
    user = _logged_in_user()
    if user is None:
        return None
    host, login = user

    def matches(path: Path) -> bool:
        payload = _load_profile_metadata(path) or {}
        profile_host = payload.get("host") or _DEFAULT_HOST
        return profile_host == host and payload.get("login") == login

    return _matching_profile(profiles, matches)


def _profiles() -> list[Path]:
    account_dir = _account_dir()
    return sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []


def _claims_lines(claims: dict[str, str], profile: Path | None) -> list[str]:
    if not claims or claims.get("token_exists") == "no":
        return [f"{YELLOW}No Copilot token found — run: copilot-accounts login-switch <name>{RESET}"]
    return [
        f"{BOLD}Account{RESET}: {claims['account']}",
        f"{BOLD}Token{RESET}: {claims['token']}",
        f"{DIM}Profile{RESET}: {profile.stem if profile else 'untracked'}",
    ]


# ── commands ────────────────────────────────────────────────────────────────

def cmd_who() -> int:
    token = _read_active()
    profile = _active_profile(token) if token else None
    payload = _load_profile(profile) if profile else None
    if payload is None and token:
        # Untracked login: still name the account from config.json so `who`
        # does not show "—" for a signed-in user who just has no profile yet.
        payload = {"oauth_token": token}
        user = _logged_in_user()
        if user is not None:
            payload["host"], payload["login"] = user
    claims = _claims(payload or {})

    if token:
        status_lines = [
            f"{GREEN}Logged in through GitHub Copilot{RESET}",
            f"{DIM}Credential store{RESET}: {_active_source()}",
        ]
    else:
        status_lines = [
            f"{RED}Not logged in{RESET}  "
            f"{DIM}(no lastLoggedInUser in {_config_path()}, no keyring item, or ${_ENV_VARS[0]}){RESET}"
        ]
    panel("Copilot Login Status", status_lines)

    print()
    panel("Current Auth Claims", _claims_lines(claims, profile))
    if token:
        _warn_env_shadow()
    return 0 if token else 1


def cmd_save(name: str | None = None) -> int:
    token = _read_active()
    if not token:
        log_red("❌ No GitHub Copilot login found. Run: copilot-accounts login-switch <name>")
        return 1
    payload: JsonDict = {"oauth_token": token}
    user = _logged_in_user()
    if user is not None:
        # config.json's login is what keys the keyring item, so it outranks the
        # /user lookup (which only fills in email/id, or login on an env token).
        payload["host"], payload["login"] = user
    identity = _fetch_identity(token) or {}
    for key in ("login", "name", "email", "id"):
        value = identity.get(key)
        if value and key not in payload:
            payload[key] = value

    profile = _profile_file(_derived_name(payload) if name is None else name)
    if profile is None:
        return 1
    if not _save_profile(profile, payload):
        return 1
    _set_marker(profile)
    success_panel(
        "Saved Copilot profile",
        profile.stem,
        _claims_lines(_claims(payload), profile),
        title=f"Profile: {profile.stem}",
        details=(f"→ {profile}",),
    )
    return 0


_TABLE_COLUMNS = [
    ("PROFILE", "profile"),
    ("ACCOUNT", "account"),
    ("PLAN", "plan"),
    ("ID", "id"),
    ("MONTH USED", "usage_premium"),
    ("REMAINING", "remaining"),
    ("UPDATED", "usage_updated"),
    ("AUTH", "auth"),
    ("STATE", "state"),
]


def _has_quota(usage: copilot_usage.UsageSnapshot) -> bool:
    return any((usage.premium, usage.chat, usage.completions))


def _usage_cell(window) -> str:
    if window is None:
        return f"{DIM}—{RESET}"
    color = usage_color(window.percentage)
    if window.reset_time is None:
        return f"{color}{window.percentage}%{RESET} · reset unknown"
    return format_usage_window(window, "1month", f"{color}{window.percentage}%{RESET}")


def _remember_plan(path: Path, plan: str | None) -> None:
    """Cache the live plan in the profile file so the switch picker can show it
    without a network call. Metadata only — the secret store is never touched."""
    meta = _load_profile_metadata(path)
    if plan and meta is not None and meta.get("plan") != plan:
        meta["plan"] = plan
        _write_json(path, meta)


def _fetch_profile(path: Path) -> tuple[JsonDict, copilot_usage.UsageSnapshot]:
    payload = _load_profile(path) or {}
    token = _token(payload)
    identity = _fetch_identity(token) if token else None
    for key in ("login", "name", "email", "id"):
        if identity and identity.get(key) is not None:
            payload[key] = identity[key]
    usage = copilot_usage.fetch_usage(token)
    payload["auth"] = (
        "missing" if not token else
        "valid" if identity is not None or usage.refreshed_at is not None else
        "rejected" if usage.error and usage.error.startswith("HTTP 401 ") else
        "unknown"
    )
    return payload, usage


def cmd_list(*, fetch_usage: bool = True, only_active: bool = False, json_output: bool = False) -> int:
    profiles = _profiles()
    if not profiles:
        if json_empty_list(json_output):
            return 0
        log_yellow("⚠️  No saved Copilot profiles.")
        print(
            f"{DIM}   Add one with: copilot-accounts save <profile_name>{RESET}",
            file=sys.stderr,
        )
        return 0

    active = _listed_active_profile(profiles)
    if only_active:
        if active is None:
            if json_empty_list(json_output):
                return 0
            print_no_active_account("Copilot", "copilot-accounts")
            return 0
        profiles = [active]

    empty = copilot_usage.empty_usage()
    if fetch_usage:
        spinner = Spinner("Fetching Copilot quota…")
        with spinner:
            readings = fetch_parallel(
                profiles,
                _fetch_profile,
                spinner,
                "Fetching Copilot quota…",
                labels=[path.stem for path in profiles],
            )
    else:
        readings = [(_load_profile_metadata(path) or {}, empty) for path in profiles]
    for path, (_payload, usage) in zip(profiles, readings):
        _remember_plan(path, usage.plan)
    last = usage_cache.with_last_readings(
        "copilot", [(path, _account_key(payload), usage) for path, (payload, usage) in zip(profiles, readings)]
    )
    # --json stays live-only: quota_reset compares its readings to detect a reset.
    if not json_output:
        readings = [(payload, usage) for (payload, _live), usage in zip(readings, last)]

    if json_output:
        # Same envelope every other provider prints. `quota_snapshots` is an
        # undocumented endpoint, so a profile whose quota could not be read
        # degrades to grok/vibe's no-quota shape instead of failing the command.
        print(
            json.dumps(
                [
                    {
                        "name": path.stem,
                        "active": path == active,
                        "account": _label(payload),
                        "login": payload.get("login"),
                        "email": payload.get("email"),
                        "id": payload.get("id"),
                        "auth": payload.get("auth", "unknown"),
                        "usage": {
                            "monthly": usage_window_to_json(usage.plan_usage),
                            "unit": "AIC" if usage.token_based_billing else "requests",
                            "used": usage.used,
                            "entitlement": usage.entitlement,
                            "remaining": usage.remaining,
                            "unlimited": usage.unlimited,
                            "premium": usage_window_to_json(usage.premium),
                            "chat": usage_window_to_json(usage.chat),
                            "completions": usage_window_to_json(usage.completions),
                            "plan": usage.plan,
                            "refreshed_at": usage.refreshed_at,
                            "error": usage.error,
                        }
                        if _has_quota(usage)
                        else None,
                        "no_quota_api": not _has_quota(usage),
                    }
                    for path, (payload, usage) in zip(profiles, readings)
                ]
            )
        )
        return 0

    states = state_cells([(path, _account_key(payload)) for path, (payload, _u) in zip(profiles, readings)], {active})
    rows = []
    for path, (payload, usage), state in zip(profiles, readings, states):
        is_active = path == active
        unit = "AIC" if usage.token_based_billing else "requests"
        used = "unlimited" if usage.unlimited else _usage_cell(usage.plan_usage)
        if not usage.unlimited and usage.used is not None and usage.entitlement is not None:
            used += f" · {usage.used:g}/{usage.entitlement:g} {unit}"
        remaining = (
            "unlimited" if usage.unlimited else
            f"{usage.remaining:g} {unit}" if usage.remaining is not None else "—"
        )
        rows.append(
            {
                "profile": f"{GREEN}{BOLD}{path.stem}{RESET}" if is_active else path.stem,
                "account": _label(payload),
                "plan": usage.plan or f"{DIM}—{RESET}",
                "id": str(payload.get("id") or "—"),
                "usage_premium": used,
                "remaining": remaining,
                "usage_updated": copilot_usage.format_refreshed_at(usage),
                "auth": payload.get("auth", "unknown"),
                "state": state,
            }
        )
    if only_active:
        print(f"{BOLD}Current Copilot account{RESET}")
    else:
        print(f"{BOLD}Saved Copilot profiles{RESET}  {DIM}({len(rows)}){RESET}")
    accounts_table(rows, _TABLE_COLUMNS, align_keys=("usage_premium",), numeric_keys=("remaining",))
    return 0


def _backup_active() -> bool:
    """Back up the current token before switching. Always succeeds — the
    return value from ``profile_secrets.backup`` says *where* it landed
    (store vs. plaintext fallback), not whether it worked."""
    token = _read_active()
    if not token:
        return True
    profile_secrets.backup("copilot", json.dumps({"oauth_token": token}))
    return True


def cmd_switch(name: str) -> int:
    profile = _profile_file(name)
    if profile is None:
        return 1
    payload = _load_profile(profile)
    if payload is None:
        log_red(f"❌ Profile is unreadable or missing: {name}")
        return 1
    if not _token(payload):
        log_red(f"❌ Profile has no Copilot token: {name}")
        return 1
    login = payload.get("login")
    if not isinstance(login, str) or not login:
        log_red(
            "❌ Profile has no GitHub login to key the keyring item on — "
            f"re-save it: copilot-accounts save {name}"
        )
        return 1
    host = payload.get("host")
    host = host if isinstance(host, str) and host else _DEFAULT_HOST
    if not _backup_active():
        return 1
    if not _write_active(_token(payload), host, login):
        return 1
    _set_marker(profile)
    ok("Switched Copilot profile to", profile.stem)
    print(f"{DIM}   Copilot CLI will use this account on its next launch.{RESET}")
    print()
    return cmd_who()


def _autoswitch_probe(name: str, token: str | None = None) -> UsageWindow | None:
    """Read the monthly window with the current login or the spare's own token."""
    if token is None:
        path = _profile_file(name)
        token = _token(_load_profile(path)) if path is not None else None
    usage = copilot_usage.fetch_usage(token)
    return None if usage.error else usage.plan_usage


def _autoswitch_switch(name: str) -> bool:
    return cmd_switch(name) == 0


def cmd_autoswitch() -> int:
    profiles = _profiles()
    stored = _read_stored_token()
    env = _env_token() if stored is None else None
    token = stored or (env[1] if env else None)
    active_profile = _active_profile(token) if token else None
    if active_profile is None and stored:
        # Copilot can replace the token without changing the signed-in host/login.
        active_profile = _listed_active_profile(profiles)
    active = active_profile.stem if active_profile is not None else None
    outcome = autoswitch.run_autoswitch(
        "copilot",
        [path.stem for path in profiles],
        active,
        lambda name: _autoswitch_probe(name, token if name == active else None),
        _autoswitch_switch,
        # No restart hook: Copilot CLI reads the keyring on its next launch, and
        # there is no resume command to spawn (providers.py leaves it verdictless).
    )
    if outcome.reason == "disabled":
        log_yellow("⚠️  Auto-switch is disabled (see ~/.ai-accounts/config.json: enabled).")
    elif outcome.reason == "no_active":
        log_yellow("⚠️  No active Copilot profile — nothing to auto-switch from.")
    elif outcome.reason == "unknown":
        log_yellow(f"⚠️  Could not determine usage for {outcome.from_profile}.")
    elif outcome.reason == "below_threshold":
        print(f"{outcome.from_profile} is at {outcome.used_pct}% used — below the switch threshold.")
    elif outcome.reason == "no_candidate":
        log_yellow(
            f"⚠️  {outcome.from_profile} is at {outcome.used_pct}% used and no other "
            "Copilot account is available to switch to."
        )
    elif outcome.reason == "switch_failed":
        log_red(f"❌ {outcome.error}")
    else:  # "switched"
        ok("Auto-switched Copilot account", f"{outcome.from_profile} → {outcome.to_profile}")
    return 1 if outcome.reason == "switch_failed" else 0


def _picker_items(profiles: list[Path]) -> list[tuple[str, str | None, str]]:
    """(name, account, plan) rows; plan is the one `list` last cached."""
    items = []
    for path in profiles:
        meta = _load_profile_metadata(path)
        label = _label(meta)
        items.append((path.stem, None if label == "—" else label, (meta or {}).get("plan") or "—"))
    return items


def _pick(action: Callable[[str], int], verb: str) -> int:
    """Shared switch/remove picker: both commands render the same rows."""
    profiles = _profiles()
    if not profiles:
        log_yellow("⚠️  No saved Copilot profiles.")
        return 1
    return choose_and_run(
        "a Copilot", _picker_items(profiles), action,
        cancel_message=f"{verb.capitalize()} cancelled.",
        active=p.stem if (p := _listed_active_profile(profiles)) else None,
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
        profile_secrets.delete(profile, "copilot")
    except OSError as exc:
        log_red(f"❌ Could not remove profile: {exc}")
        return 1
    if _active_profile() is None:
        _marker_file().unlink(missing_ok=True)
    ok("Removed Copilot profile", profile.stem, bold=False)
    return 0


def cmd_remove_interactive() -> int:
    return _pick(cmd_remove, "remove")


def cmd_sync() -> int:
    token = _read_active()
    profile = _active_profile(token)
    if not token or profile is None:
        log_yellow("⚠️  No unambiguous current profile — run: copilot-accounts switch <name>")
        return 1
    payload = _load_profile(profile) or {}
    payload["oauth_token"] = token
    user = _logged_in_user()
    if user is not None:
        payload["host"], payload["login"] = user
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


def cmd_refresh(name: str | None = None, *, everything: bool = False) -> int:
    """Verify a token is still accepted by GitHub.

    ASSUMPTION: Copilot CLI tokens are long-lived GitHub OAuth tokens with no
    refresh token, so — like vibe — there is nothing to renew; the useful
    answer is whether the saved token still authenticates.
    """
    if everything:
        profiles = _profiles()
    else:
        target = _profile_file(name) if name else _active_profile()
        profiles = [target] if target is not None and target.is_file() else []
    if not profiles:
        log_yellow("⚠️  No Copilot profile to verify.")
        return 1

    # The ❌ line's wording is what refresh_report and autoswitch_timer's
    # _REVOKED_MARKERS key on — reword it and the scheduled alert goes silent.
    failed = 0
    for path in profiles:
        token = _token(_load_profile(path))
        status = _token_status(token) if token else "missing"
        if status == "valid":
            ok("Token still valid", path.stem, bold=False)
            continue
        failed += 1
        if status == "revoked":
            log_red(f"❌ Token revoked for {path.stem}: GitHub rejected it (HTTP 401)")
        elif status == "missing":
            log_yellow(f"⚠️  No token readable for '{path.stem}'.")
        else:
            log_yellow(f"⚠️  Could not reach GitHub to verify '{path.stem}' — try again later.")
            continue
        log_yellow(f"   Re-login with: copilot-accounts login-switch {path.stem}")
    return 1 if failed else 0


def cmd_login_switch(name: str) -> int:
    executable = shutil.which("copilot")
    if executable is None:
        log_red("❌ GitHub Copilot CLI is required. Install it: npm install -g @github/copilot")
        return 1
    # ASSUMPTION: `copilot login` is the non-interactive login entry point. If
    # this build has no such subcommand it exits non-zero and the hint below
    # points at the in-REPL `/login` flow instead.
    result = subprocess.run([executable, "login"])
    if result.returncode != 0:
        log_yellow("⚠️  `copilot login` failed — log in with `/login` inside `copilot`, then:")
        log_yellow(f"   copilot-accounts save {name}")
        return result.returncode
    return cmd_save(name)


@quiet_keyboard_interrupt
def main(argv: list[str] | None = None) -> int:
    argv = normalize_command_argv(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(format_help(i18n.t("help.copilot", default=HELP)))
        return 0
    command, *rest = argv
    if command == "config":
        return cm.cmd_config(rest, prog="copilot-accounts")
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
        if "--all" in rest:
            return cmd_refresh(everything=True)
        return cmd_refresh(rest[0] if rest else None)
    if command == "sync":
        return cmd_sync()
    if command == "autoswitch":
        return cmd_autoswitch()
    if command == "login-switch":
        if not rest:
            log_red("Usage: copilot-accounts login-switch <profile_name>")
            return 1
        return cmd_login_switch(rest[0])
    log_unknown_command(command)
    print(format_help(i18n.t("help.copilot", default=HELP)))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
