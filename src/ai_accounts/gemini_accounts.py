from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import TypeAlias

from . import autoswitch, gemini_usage, i18n
from . import config_menu as cm
from . import profile_secrets as ps
from ._present import (
    _ANSI_RE as _ANSI_RE,
)
from ._present import (
    accounts_table,
    choose_and_run,
    expiry_status,
    format_help,
    highlight_cmd,
    ok,
    panel,
    success_panel,
    usage_color,
)
from ._utils import (
    ACCOUNT_COMMANDS,
    BOLD,
    DIM,
    GREEN,
    MAGENTA,
    RED,
    RESET,
    YELLOW,
    Spinner,
    atomic_write_json,
    email_local_part,
    ensure_tool,
    go_keyring_available,
    go_keyring_delete,
    go_keyring_read,
    go_keyring_write,
    has_control_chars,
    have,
    log_red,
    log_unknown_command,
    log_yellow,
    normalize_command_argv,
    oauth_token_refresh,
    plan_tier_color,
    quiet_keyboard_interrupt,
    resolve_data_dir,
)
from .usage_format import (
    UsageWindow,
    capitalize_first,
    credential_status_prefix,
    format_usage_window,
    json_empty_list,
    print_no_active_account,
    state_cells,
    usage_window_to_json,
)

JsonValue: TypeAlias = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)
JsonDict: TypeAlias = dict[str, JsonValue]
Claims: TypeAlias = dict[str, str | int | bool | None]


def _string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


HELP = """agy-accounts — manage multiple Antigravity OAuth profiles

PLATFORM
  macOS / Windows / Linux — the official agy session lives in the OS credential
  store (Keychain / Credential Manager / Secret Service). Linux additionally
  needs `secret-tool` from libsecret.

USAGE
  agy-accounts who                   Show the selected Antigravity account
  agy-accounts current               Alias for `who`
  agy-accounts save [<name>]         Save the current login as a reusable profile;
                                     no name = derive it from the active account's
                                     email, falling back to a stable token label
  agy-accounts list [--refresh] [--json]
                                     List saved profiles (table view); --refresh
                                     fetches live quota when cached-list mode is on;
                                     --json prints one JSON array instead of the table
  agy-accounts usage [--json]        Show only the active account's quota row;
                                     --json prints one JSON array instead of the table
  agy-accounts switch [<name>]       Switch by name; no name = interactive picker
  agy-accounts remove [<name>]       Delete by name; no name = interactive picker
  agy-accounts refresh [<name>]      Renew tokens via the Google OAuth refresh grant
                                     (no browser, no agy launch; falls back to agy);
                                     no name = refresh active session + sync it back
  agy-accounts refresh --all         Refresh every saved profile
  agy-accounts sync                  Copy the active auth back to its matching profile
  agy-accounts autoswitch            Leave the active account when its quota runs out
                                     (measures candidates for real when no agy or
                                     Antigravity IDE is running; otherwise ranks them
                                     by their last reading, and a candidate with no
                                     reading at all needs "agy_blind_switch": true)
  agy-accounts login-switch <name>   Antigravity Google login + save as <name>
  agy-accounts api-schema            Print the field names and types of agy's quota and
                                     user-status replies as JSON (no values) — for
                                     watching agy's undocumented API for changes
  agy-accounts config                Interactive config menu shared by every ai-accounts CLI
                                     (works even where the credential store is
                                     unreachable)
  agy-accounts config get [key]      Print the shared auto-switch config (or one key)
  agy-accounts config set <k> <v>    Set one shared config key (rejects unknown keys)
  agy-accounts update | --update     Update to the latest release (no prompts)
  agy-accounts -h | --help | help    Show this help

EXAMPLES
  agy-accounts login-switch personal
  agy-accounts login-switch work
  agy-accounts list
  agy-accounts switch
  agy-accounts switch personal
  agy-accounts save
  agy-accounts remove
  agy-accounts refresh --all
  agy-accounts who

Profiles live under ~/.ai-accounts/antigravity/accounts/<name>.json.
Treat that directory as sensitive — a profile's Google OAuth tokens live in
the OS credential store when one is available, or inline as a plaintext
fallback otherwise.
"""


# ── paths ─────────────────────────────────────────────────────────────────
def _store_paths() -> tuple[str, Path, Path]:
    """(env override, default, legacy) of the store root; also read by migrations."""
    return (
        "ANTIGRAVITY_HOME",
        Path.home() / ".ai-accounts" / "antigravity",
        Path.home() / ".codexbar" / "antigravity",
    )


def _antigravity_dir() -> Path:
    return resolve_data_dir(*_store_paths(), label="Antigravity store")


def _account_dir() -> Path:
    override = os.environ.get("ANTIGRAVITY_ACCOUNT_DIR")
    return Path(override) if override else _antigravity_dir() / "accounts"


def _drop_stale_mirror() -> None:
    """Delete the plaintext ``oauth_creds.json`` mirror older versions kept.

    The live session only ever lived in the keyring; the mirror was a cache
    nothing reads any more. Only the default path under the store root — a
    user-set ``ANTIGRAVITY_OAUTH_JSON`` may point at a vendor file.
    """
    try:
        (_antigravity_dir() / "oauth_creds.json").unlink(missing_ok=True)
    except OSError:
        pass


# Saved-profile tokens live in the OS credential store (see profile_secrets).
# refresh_token first: the metadata fingerprint is taken from the first one.
_STORE_TOOL = "antigravity"
_SECRET_FIELDS = ("refresh_token", "access_token", "id_token", "client_secret")


_KEYCHAIN_SERVICE = "gemini"
_KEYCHAIN_ACCOUNT = "antigravity"

# Upper bound on how long login-switch waits for a genuinely new credential.
# A running Antigravity IDE re-writes the deleted keyring session instantly, so
# without a ceiling the poll loop would spin forever waiting for a login the
# CLI can't trigger on its own.
_LOGIN_TIMEOUT_SECONDS = 180


def _read_cli_keyring_secret() -> str | None:
    """The live `agy` session as plaintext JSON, or None if there isn't one."""
    return go_keyring_read(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)


def _auth_from_keyring_secret(secret: str) -> JsonDict | None:
    try:
        payload = json.loads(secret)
    except ValueError:
        return None
    token = payload.get("token") if isinstance(payload, dict) else None
    if not isinstance(token, dict):
        return None
    auth = dict(token)
    expiry = auth.pop("expiry", None)
    if isinstance(expiry, str):
        try:
            auth["expiry_date"] = int(
                datetime.fromisoformat(expiry.replace("Z", "+00:00")).timestamp()
                * 1000
            )
        except ValueError:
            pass
    auth["auth_method"] = payload.get("auth_method", "consumer")
    return auth


def _keyring_secret_from_auth(auth: JsonDict) -> str | None:
    access_token = _string(auth.get("access_token"))
    refresh_token = _string(auth.get("refresh_token"))
    if not access_token or not refresh_token:
        return None
    token: JsonDict = {
        "access_token": access_token,
        "token_type": _string(auth.get("token_type")) or "Bearer",
        "refresh_token": refresh_token,
    }
    expiry_ms = auth.get("expiry_date")
    if isinstance(expiry_ms, int | float):
        token["expiry"] = datetime.fromtimestamp(
            expiry_ms / 1000
        ).astimezone().isoformat()
    payload = {
        "token": token,
        "auth_method": _string(auth.get("auth_method")) or "consumer",
    }
    return json.dumps(payload, separators=(",", ":"))


def _store_keychain_secret(secret: str) -> bool:
    return go_keyring_write(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT, secret)


def _write_cli_auth_text(auth_text: str) -> bool:
    try:
        auth = json.loads(auth_text)
    except ValueError:
        return False
    if not isinstance(auth, dict):
        return False
    secret = _keyring_secret_from_auth(auth)
    if secret is None:
        return False
    # A switch to the already-live profile needs no Keychain mutation.  Besides
    # avoiding needless writes, this keeps the normal path entirely noninteractive.
    return _read_cli_keyring_secret() == secret or _store_keychain_secret(secret)


def _delete_cli_auth() -> bool:
    return go_keyring_delete(_KEYCHAIN_SERVICE, _KEYCHAIN_ACCOUNT)


def _restore_cli_auth(auth_text: str | None) -> None:
    if auth_text is None:
        _delete_cli_auth()
    else:
        _write_cli_auth_text(auth_text)


def _profile_file(name: str) -> Path | None:
    if has_control_chars(name):
        log_red("❌ Profile name contains invalid characters (control characters)")
        return None
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
    if not safe:
        log_red("❌ Profile name cannot be empty")
        return None
    return _account_dir() / f"{safe}.json"


def _current_profile_marker() -> Path:
    return _account_dir() / ".current-profile"


def _marked_profile() -> Path | None:
    marker = _current_profile_marker()
    try:
        name = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not name or re.sub(r"[^a-zA-Z0-9._-]", "_", name) != name:
        return None
    profile = _account_dir() / f"{name}.json"
    return profile if profile.is_file() else None


def _set_current_profile(profile: Path) -> None:
    marker = _current_profile_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(profile.stem, encoding="utf-8")
    marker.chmod(0o600)


# ── JWT claim decoding (no raw tokens ever printed) ─────────────────────────


def _decode_jwt_payload(token: str | None) -> JsonDict | None:
    if not token or "." not in token:
        return None
    try:
        payload = token.split(".")[1]
        padded = payload.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        result = json.loads(base64.b64decode(padded).decode("utf-8"))
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def _find_deep(obj: JsonValue, keys: tuple[str, ...]) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    for value in obj.values():
        found = _find_deep(value, keys)
        if found:
            return found
    return None


def _format_unix_time(value: object) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


# A genuine Antigravity/Google OAuth credential always carries at least one
# of these top-level keys (written by both the keyring round-trip and the
# OAuth refresh response). A file that parses as JSON but has none of them is
# a misfiled/foreign credential (e.g. an x.ai record dropped in this dir by
# mistake) rather than a merely-expired one — see plan.md §2.4.
_EXPECTED_OAUTH_KEYS = ("access_token", "refresh_token", "expiry_date")


def _claims_from_auth(auth: JsonDict) -> Claims:
    """Extract non-secret account claims from parsed Antigravity credentials.

    Identity comes from the ``id_token`` JWT (email / name / Google ``sub``).
    Token expiry comes from ``expiry_date`` (epoch **milliseconds**, Google's
    convention), falling back to the id_token's ``exp`` (seconds)."""
    id_claims = auth.get("id_token_claims")
    claims = _decode_jwt_payload(_string(auth.get("id_token"))) or (
        id_claims if isinstance(id_claims, dict) else {}
    )

    exp = None
    expiry_ms = auth.get("expiry_date")
    if isinstance(expiry_ms, (int, float)):
        exp = int(expiry_ms / 1000)
    else:
        token_expiry = claims.get("exp")
        if isinstance(token_expiry, int | float):
            exp = int(token_expiry)

    return {
        "email": _find_deep(claims, ("email", "preferred_username"))
        or _string(auth.get("email")),
        "name": _find_deep(claims, ("name", "given_name")),
        "account_id": _string(claims.get("sub")),
        "hosted_domain": _string(claims.get("hd")),
        "issuer": _string(claims.get("iss")),
        "expires_epoch": exp,
        "expires_str": _format_unix_time(exp),
        "refreshable": bool(_string(auth.get("refresh_token"))),
        "malformed": not any(key in auth for key in _EXPECTED_OAUTH_KEYS),
    }


def _claims_from_text(text: str) -> Claims | None:
    try:
        return _claims_from_auth(json.loads(text))
    except Exception:
        return None


def _read_claims(auth_path: Path) -> Claims | None:
    """Claims of a saved profile from its file alone — never reads the store."""
    meta = ps.load_metadata(auth_path)
    if meta is None:
        return None
    try:
        claims = _claims_from_auth(meta)
    except Exception:
        return None
    marker = meta.get(ps.SECRETS_KEY)
    if isinstance(marker, dict):
        claims["refreshable"] = bool(marker.get("has_refresh_token"))
        claims["malformed"] = False
    return claims


def _with_id_claims(auth: JsonDict) -> JsonDict:
    """*auth* plus its id_token's decoded (non-secret) claims, so a profile
    whose id_token went to the store still shows its identity from metadata."""
    claims = _decode_jwt_payload(_string(auth.get("id_token")))
    return {**auth, "id_token_claims": claims} if claims else auth


def _load_profile(path: Path) -> JsonDict | None:
    """The full saved profile, tokens included (migrates a plaintext file)."""
    auth = ps.load(path, _STORE_TOOL, _SECRET_FIELDS)
    if auth is None or "id_token_claims" in auth:
        return auth
    auth = _with_id_claims(auth)
    if "id_token_claims" not in auth:
        return auth  # the usual agy profile: no id_token at all
    meta = ps.load_metadata(path)
    if meta is not None and ps.SECRETS_KEY in meta:
        # The migration just moved id_token out of the file: keep its identity.
        meta["id_token_claims"] = auth["id_token_claims"]
        try:
            atomic_write_json(path, meta)
        except OSError:
            pass
    return auth


def _profile_base(path: Path) -> JsonDict:
    """What a fold-back merges onto: the full profile, or — when its store entry
    is gone — at least its metadata (email etc.); the marker is dropped on save."""
    return _load_profile(path) or ps.load_metadata(path) or {}


def _save_profile(path: Path, auth: JsonDict) -> None:
    """Tokens to the OS store, metadata to *path* (plaintext fallback, 0600)."""
    ps.save(path, _STORE_TOOL, _with_id_claims(auth), _SECRET_FIELDS)


def _token_key_from_auth(auth: JsonDict) -> str | None:
    for key in ("refresh_token", "access_token"):
        value = auth.get(key)
        if isinstance(value, str) and value:
            return ps.fingerprint(value)
    return None


def _token_key_from_path(path: Path) -> str | None:
    """Token fingerprint of a saved profile — metadata only, no store read."""
    meta = ps.load_metadata(path)
    if meta is None:
        return None
    marker = meta.get(ps.SECRETS_KEY)
    if isinstance(marker, dict):
        return _string(marker.get("fingerprint"))
    return _token_key_from_auth(meta)


def _read_active_auth_text() -> str | None:
    _drop_stale_mirror()
    secret = _read_cli_keyring_secret()
    if secret is None:
        return None
    auth = _auth_from_keyring_secret(secret)
    return None if auth is None else json.dumps(auth)


def _read_active_claims() -> Claims | None:
    text = _read_active_auth_text()
    return _claims_from_text(text) if text else None


def _identity_label(claims: Claims | None) -> str:
    if not claims:
        return "(unreadable)"
    email = _string(claims.get("email"))
    name = _string(claims.get("name"))
    if name and email:
        return f"{name} <{email}>"
    return email or name or "(unknown)"


def _identity_key(claims: Claims | None) -> str | None:
    """Key used to decide whether a saved profile matches the live auth file."""
    if not claims:
        return None
    return _string(claims.get("account_id")) or _string(claims.get("email"))


def _active_profile(active_text: str | None = None) -> Path | None:
    text = active_text if active_text is not None else _read_active_auth_text()
    if text is None:
        return None
    active_token = _token_key_from_auth(json.loads(text)) if text else None
    active_identity = _identity_key(_claims_from_text(text))

    marked = _marked_profile()
    if marked is not None:
        if active_token is not None and _token_key_from_path(marked) == active_token:
            return marked
        if (
            active_identity is not None
            and _identity_key(_read_claims(marked)) == active_identity
        ):
            return marked
        if active_identity is None:
            return marked

    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    if active_token is not None:
        token_matches = [p for p in profiles if _token_key_from_path(p) == active_token]
        if len(token_matches) == 1:
            return token_matches[0]
    identity_matches = [
        p
        for p in profiles
        if active_identity is not None
        and _identity_key(_read_claims(p)) == active_identity
    ]
    return identity_matches[0] if len(identity_matches) == 1 else None


_SLOT_TAKEN_NOTE = (
    "another agy session rewrote the keyring in the meantime, so its token was not "
    "folded back into the profile."
)


def _fold_back_text(profile_auth: JsonDict, live_text: str | None) -> str | None:
    """*live_text* if the keyring still carries *profile_auth*'s refresh token, else None.

    The keyring slot is shared: a running `agy` session or the IDE can rewrite
    it between our probe and the read-back. Google never rotates a refresh
    token on the refresh grant, so a different one means the blob is another
    session's — folding it back hands this profile another account's tokens
    (five of six saved profiles ended up on the wrong Google account that way)."""
    if live_text is None:
        return None
    expected = _string(profile_auth.get("refresh_token"))
    live = _string(json.loads(live_text).get("refresh_token"))
    return live_text if expected and live == expected else None


def _copy_active_auth_to(dest: Path) -> None:
    """Copy the active Antigravity auth to dest. Refuses to write when dest already
    holds a DIFFERENT account — fold-back/sync callers only ever sync the same
    account, and a cross-account write would destroy dest's only token copy."""
    text = _read_active_auth_text()
    if text is None:
        return
    if dest.is_file():
        dest_key = _identity_key(_read_claims(dest))
        text_key = _identity_key(_claims_from_text(text))
        if dest_key is not None and text_key is not None and dest_key != text_key:
            log_yellow(
                f"⚠️  Not syncing active auth into {dest.name}: it belongs to a different account."
            )
            return
        # agy keyring blobs carry no id_token/email, so identity can't be
        # compared; the refresh-token fingerprint is then the only tie to dest.
        dest_token = _token_key_from_path(dest)
        if (
            (dest_key is None or text_key is None)
            and dest_token is not None
            and dest_token != _token_key_from_auth(json.loads(text))
        ):
            log_yellow(f"⚠️  Not syncing active auth into {dest.name}: {_SLOT_TAKEN_NOTE}")
            return
    active_auth = json.loads(text)
    if dest.is_file():
        active_auth = {**_profile_base(dest), **active_auth}
    _save_profile(dest, active_auth)


# ── direct Google OAuth refresh (no agy subprocess) ─────────────────────────

# Antigravity's access token lives ~1h, so the proactive window has to be small:
# Codex's 24h skew would mark every healthy Antigravity token "about to expire".
_REFRESH_SKEW_SECONDS = 300

_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"

# The desktop client's OAuth id/secret ship in plain text inside the app bundle;
# they are a public-client credential pair, not a user secret, but they are still
# never printed — only handed to the token endpoint.
_APP_MAIN_JS = "Contents/Resources/app/out/main.js"
_CLIENT_ID_RE = re.compile(r"\d+-[A-Za-z0-9]{20,}\.apps\.googleusercontent\.com")
_CLIENT_SECRET_RE = re.compile(r"GOCSPX-[A-Za-z0-9_-]{20,}")

# Not an error the user should act on: it only means "use the agy CLI path".
_NO_CLIENT_CREDENTIALS = "no Google client credentials"


def _antigravity_app_paths() -> tuple[Path, ...]:
    return (
        Path("/Applications/Antigravity.app"),
        Path.home() / "Applications" / "Antigravity.app",
    )


@cache
def _client_credentials() -> tuple[str, str] | None:
    """(client_id, client_secret) for the Antigravity OAuth client, or None.

    Env override first, then discovery from the installed app bundle. Cached:
    `refresh --all` must not re-scan a 12 MB bundle once per profile. Returns
    None — never raises, never logs a value — when neither source resolves, and
    callers fall back to the agy CLI refresh."""
    client_id = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET")
    if client_id and client_secret:
        return client_id, client_secret
    for app in _antigravity_app_paths():
        try:
            blob = (app / _APP_MAIN_JS).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        found_id = _CLIENT_ID_RE.search(blob)
        found_secret = _CLIENT_SECRET_RE.search(blob)
        if found_id and found_secret:
            return found_id.group(0), found_secret.group(0)
    return None


def _http_error_message(code: int, detail: str) -> str:
    """Antigravity's classifier for the shared refresh helper. Google answers
    400 for both a malformed request and a dead refresh token, so the JSON body
    decides — only ``invalid_grant`` means the token itself is gone."""
    error = ""
    try:
        body = json.loads(detail)
        if isinstance(body, dict):
            error = _string(body.get("error")) or ""
    except ValueError:
        pass
    if error == "invalid_grant":
        return "revoked: refresh token rejected (invalid_grant)"
    if error:
        # invalid_client / unauthorized_client etc. mean our *client* credentials
        # are wrong — a fresh user login would not fix that, so not "revoked".
        return f"HTTP {code} from token endpoint ({error})"
    return f"HTTP {code} from token endpoint"


def _is_revoked_error(error: str | None) -> bool:
    """True only when Google rejected the refresh token itself — the one case a
    browser re-login fixes. Network errors, 5xx and client-credential problems
    are transient/fallback-worthy, and must never pop a login."""
    return (error or "").startswith("revoked")


def _oauth_refresh(refresh_token: str) -> tuple[dict | None, str | None]:
    """Exchange a refresh_token for a fresh access token against Google.
    (response, None) on success, (None, error) on failure — never raises, never
    logs tokens. Google does not rotate the refresh token on this grant."""
    credentials = _client_credentials()
    if credentials is None:
        return None, _NO_CLIENT_CREDENTIALS
    client_id, client_secret = credentials
    return oauth_token_refresh(
        _OAUTH_TOKEN_URL,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        form_encoded=True,
        http_error=_http_error_message,
    )


def _apply_refreshed_auth(auth: JsonDict, refreshed: dict) -> JsonDict:
    """Merge a token response into a credential dict. ``expiry_date`` is Google's
    epoch-**milliseconds** field, recomputed from ``expires_in`` seconds."""
    updated = dict(auth)
    access_token = _string(refreshed.get("access_token"))
    if access_token:
        updated["access_token"] = access_token
    token_type = _string(refreshed.get("token_type"))
    if token_type:
        updated["token_type"] = token_type
    expires_in = refreshed.get("expires_in")
    if isinstance(expires_in, int | float):
        updated["expiry_date"] = int((time.time() + int(expires_in)) * 1000)
    return updated


def _direct_refresh_auth(auth: JsonDict) -> tuple[JsonDict | None, str | None]:
    """Refresh one parsed credential straight against Google.
    (updated credential, None) on success; (None, error) otherwise, where the
    error is `_NO_CLIENT_CREDENTIALS`, a "revoked: …" message, or transient."""
    refresh_token = _string(auth.get("refresh_token"))
    if not refresh_token:
        return None, "revoked: no refresh_token in the saved credential"
    refreshed, error = _oauth_refresh(refresh_token)
    if refreshed is None:
        return None, error
    return _apply_refreshed_auth(auth, refreshed), None


def _direct_refresh_profile(profile_file: Path) -> tuple[JsonDict | None, str | None]:
    """`_direct_refresh_auth` for a saved profile, persisting the result.

    On success the profile file is rewritten atomically and — when it is the
    live account — mirrored into the keyring blob (`expiry_date` ms → the
    keyring's ISO-8601 `expiry`) so agy sees the fresh token too."""
    auth = _load_profile(profile_file)
    if auth is None:
        return None, "unreadable credential file"
    updated, error = _direct_refresh_auth(auth)
    if updated is None:
        return None, error
    try:
        _save_profile(profile_file, updated)
    except OSError as exc:
        return None, f"could not write {profile_file.name}: {exc.strerror}"
    if _active_profile() == profile_file:
        _write_cli_auth_text(json.dumps(updated))
    return updated, None


def _token_expired_or_soon(claims: Claims | None) -> bool:
    """True when the access token is expired or inside `_REFRESH_SKEW_SECONDS`
    of expiring. Unknown expiry returns False — no network call on a token we
    cannot judge."""
    if not claims:
        return False
    expires_epoch = claims.get("expires_epoch")
    if not isinstance(expires_epoch, int):
        return False
    return expires_epoch - datetime.now().timestamp() < _REFRESH_SKEW_SECONDS


def _recover_switched_auth(profile_file: Path, name: str) -> None:
    """Bring a just-activated but expired token back to life without a browser.

    Best-effort by design — the switch itself already succeeded, so nothing here
    fails the command: a revoked refresh token escalates to a login hint, and a
    transient failure (or unresolvable client credentials) leaves the tokens in
    place for the next use to retry."""
    updated, error = _direct_refresh_profile(profile_file)
    if updated is not None:
        print(f"{DIM}   (token was expired — refreshed in place){RESET}")
        return
    if _is_revoked_error(error):
        log_yellow(f"⚠️  Saved token for '{name}' is revoked — a fresh login is needed.")
        print(f"{DIM}   Run: agy-accounts login-switch {name}{RESET}")
        return
    if error == _NO_CLIENT_CREDENTIALS:
        log_yellow(
            f"⚠️  '{name}' has an expired access token and the Google client "
            f"credentials could not be resolved."
        )
        print(f"{DIM}   Run: agy-accounts refresh {name}{RESET}")
        return
    log_yellow(f"⚠️  Could not refresh after switch ({error}); agy will retry on next use.")


# ── terminal rendering ───────────────────────────────────────────────────


def _expiry_status(claims: Claims | None) -> tuple[str, str]:
    """(display text, color) — color carries meaning but text never relies on
    it alone. Refreshable-first, matching ``_list_expiry_status``: a live
    refresh token means the account is healthy regardless of the access
    token's own expiry."""
    prefix = credential_status_prefix(claims)
    if prefix is not None:
        return prefix
    if not claims or not claims.get("expires_str"):
        return "—", DIM
    now = datetime.now().timestamp()
    exp = claims["expires_epoch"]
    if not isinstance(exp, int):
        return "—", DIM
    if exp <= now:
        return f"{claims['expires_str']} (EXPIRED)", RED
    if exp - now < 24 * 3600:
        return f"{claims['expires_str']} (soon)", YELLOW
    return _string(claims["expires_str"]) or "—", GREEN


def _list_expiry_status(claims: Claims | None) -> tuple[str, str]:
    prefix = credential_status_prefix(claims)
    if prefix is not None:
        return prefix
    return expiry_status((claims or {}).get("expires_epoch"))


def _claims_lines(claims: Claims | None) -> list[str]:
    if claims is None:
        return [
            f"{YELLOW}No auth file found.{RESET} Run: {BOLD}agy-accounts login-switch <name>{RESET}"
        ]
    if claims.get("malformed"):
        return [
            f"{YELLOW}Malformed credential file — not a recognizable "
            f"Antigravity/Google OAuth record.{RESET}"
        ]

    has_any = any(
        claims.get(k)
        for k in (
            "email",
            "name",
            "account_id",
            "hosted_domain",
            "issuer",
            "expires_str",
        )
    )
    if not has_any:
        return [f"{YELLOW}No readable account claims found.{RESET}"]

    lines = [f"{BOLD}Account{RESET}       : {_identity_label(claims)}"]
    if claims.get("account_id"):
        lines.append(f"{DIM}Google ID{RESET}     : {claims['account_id']}")
    if claims.get("hosted_domain"):
        lines.append(f"{DIM}Workspace{RESET}     : {claims['hosted_domain']}")
    if claims.get("issuer"):
        lines.append(f"{DIM}Issuer{RESET}        : {claims['issuer']}")
    if claims.get("refreshable"):
        lines.append(f"{DIM}Session{RESET}       : {GREEN}Refreshable by agy{RESET}")
    else:
        expires_text, color = _expiry_status(claims)
        lines.append(f"{DIM}Access token{RESET}  : {color}{expires_text}{RESET}")
    return lines


def _short_id(value: str | None) -> str:
    if not value:
        return f"{DIM}—{RESET}"
    if len(value) <= 14:
        return value
    return f"{value[:8]}…{value[-4:]}"


def _plan_cell(plan: str | None) -> str:
    """Colored PLAN column value. Paid tier names aren't enumerable here (see
    ``gemini_usage._plan_label``), so — unlike claude/codex — every paid plan
    gets a single accent color rather than a fabricated rank; Free stays
    uncolored."""
    text = capitalize_first(plan)
    if not text:
        return f"{DIM}—{RESET}"
    if text.lower() == "free":
        return text
    return f"{plan_tier_color(text)}{text}{RESET}"


def _usage_cell(window: UsageWindow | None) -> str:
    if window is None:
        return f"{DIM}—{RESET}"
    percent = f"{usage_color(window.percentage)}{window.percentage}%{RESET}"
    if window.reset_time is None:
        return percent
    window_kind = "5h" if window.window_minutes == 5 * 60 else "weekly"
    return format_usage_window(window, window_kind, percent)


# Optional columns hide entirely when every row renders "—" for that key; the
# four usage columns right-align via the shared renderer's align_keys. The
# shared renderer owns borders/widths/padding.
_TABLE_COLUMNS = [
    ("PROFILE", "profile"),
    ("ACCOUNT", "account"),
    ("ID", "account_id"),
    ("PLAN", "plan"),
    ("GEMINI 5H USED", "gemini_5h"),
    ("GEMINI 1W USED", "gemini_weekly"),
    ("CLAUDE/GPT 5H USED", "other_5h"),
    ("CLAUDE/GPT 1W USED", "other_weekly"),
    ("UPDATED", "usage_updated"),
    ("SESSION", "expires"),
    ("STATE", "status"),
]
_OPTIONAL_COLUMNS = frozenset(
    {"account_id", "gemini_5h", "gemini_weekly", "other_5h", "other_weekly"}
)
_ALIGN_KEYS = ("gemini_5h", "gemini_weekly", "other_5h", "other_weekly")


def _print_accounts_table(rows: list[dict[str, str]]) -> None:
    accounts_table(
        rows, _TABLE_COLUMNS, optional_columns=_OPTIONAL_COLUMNS, align_keys=_ALIGN_KEYS
    )


# ── commands ─────────────────────────────────────────────────────────────


def cmd_who() -> int:
    active_text = _read_active_auth_text()
    active_profile = _active_profile(active_text)
    claims = (
        _read_claims(active_profile)
        if active_profile is not None
        else _claims_from_text(active_text or "")
    )
    active_email = _string((claims or {}).get("email"))

    status_lines = []
    if active_text is not None:
        status_lines.append(f"{GREEN}Logged in through agy keyring{RESET}")
    else:
        status_lines.append(
            f"{RED}Not logged in{RESET}  {DIM}(run `agy-accounts login-switch <name>`){RESET}"
        )
    status_lines.append(f"{DIM}Active account{RESET}: {active_email or '—'}")
    panel("Antigravity Login Status", status_lines)

    print()
    panel("Current Auth Claims", _claims_lines(claims))
    return 0


def _backfill_email(profile_file: Path, email: str | None = None) -> None:
    """agy's keyring token carries no id_token or email, so a freshly saved
    profile has no identity — the panel/table would show "(unknown)". Email only
    ever comes from the usage RPC (the same source `list` and `refresh` use);
    fetch it now and write it into the profile. Best-effort: a transient fetch
    failure just leaves the email to be backfilled on the next list/refresh.

    ``email`` short-circuits that fetch for callers that already know it —
    name-less ``save`` has to look the email up *before* it can pick a filename,
    and must not pay for the same RPC twice."""
    if email is None:
        email = gemini_usage.fetch_usage(timeout=8).email
    if not email:
        return
    # Metadata-only edit: the tokens (in the store or inline) are untouched.
    saved = ps.load_metadata(profile_file)
    if saved is None or saved.get("email") == email:
        return
    saved["email"] = email
    atomic_write_json(profile_file, saved)


def _save_profile_auth(name: str, auth_text: str, known_email: str | None = None) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1

    _account_dir().mkdir(parents=True, exist_ok=True)
    _account_dir().chmod(0o700)
    _save_profile(profile_file, json.loads(auth_text))
    _set_current_profile(profile_file)

    # Name-less `save` already paid for the identity lookup; skip both the second
    # RPC and the spinner that would advertise one.
    with nullcontext() if known_email is not None else Spinner("Fetching account identity…"):
        _backfill_email(profile_file, known_email)

    success_panel(
        "Saved Antigravity profile",
        name,
        _claims_lines(_read_claims(profile_file)),
        title=f"Profile: {name}",
        details=(f"→ {profile_file}",),
    )
    return 0


def cmd_save(name: str | None = None) -> int:
    auth_text = _read_active_auth_text()
    if auth_text is None:
        log_red("❌ No Antigravity session found in the agy keyring")
        log_yellow("   Run: agy-accounts login-switch <profile_name>")
        return 1
    known_email: str | None = None
    if name is None:
        # Unlike the other providers, agy's session carries no email. Prefer
        # the usage RPC, but retain a token-derived fallback if it cannot reply.
        with Spinner("Fetching account identity…"):
            known_email = gemini_usage.fetch_usage(timeout=8).email
        if known_email:
            name = email_local_part(known_email)
        else:
            token = _token_key_from_auth(json.loads(auth_text))
            if token is None:
                log_red("❌ Could not derive a name from the active account.")
                return 1
            # The fingerprint is sha256(token)[:16], so names match older saves.
            name = f"agy-{token[:8]}"
            known_email = ""
    return _save_profile_auth(name, auth_text, known_email)


def _validated_usage(
    usage: gemini_usage.UsageSnapshot, claims: Claims | None
) -> gemini_usage.UsageSnapshot:
    expected = _string((claims or {}).get("email"))
    if expected and usage.email and expected.casefold() != usage.email.casefold():
        return gemini_usage.UsageSnapshot(
            None, None, None, None, None, None, None, "re-login required"
        )
    return usage


# Colorized once — every `list` footer note quotes one of these two commands,
# and the color never depends on runtime state.
_REFRESH_CMD = highlight_cmd("agy-accounts list --refresh")
_CACHE_TOGGLE_OFF_CMD = highlight_cmd("ai-accounts config set agy_list_cached_usage false")
_CACHE_TOGGLE_ON_CMD = highlight_cmd("ai-accounts config set agy_list_cached_usage true")


def cmd_list(
    *,
    fetch_usage: bool = True,
    only_active: bool = False,
    refresh: bool = False,
    json_output: bool = False,
) -> int:
    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    if not profiles:
        if json_empty_list(json_output):
            return 0
        log_yellow("⚠️  No saved Antigravity profiles.")
        print(
            f"{DIM}   Add one with: agy-accounts save <profile_name>{RESET}",
            file=sys.stderr,
        )
        return 0

    active_text = _read_active_auth_text()
    profile_claims = [(p, _read_claims(p)) for p in profiles]
    active_profile = _active_profile(active_text)
    if only_active:
        if active_profile is None:
            if json_empty_list(json_output):
                return 0
            print_no_active_account("Antigravity", "agy-accounts")
            return 0
        # Filter before the fetch loop so only the active profile's session is
        # activated and queried (the loop temporarily writes each profile's auth).
        profile_claims = [(p, c) for p, c in profile_claims if p == active_profile]

    states = state_cells([(p, _identity_key(c)) for p, c in profile_claims], {active_profile})

    cached_list = (
        fetch_usage
        and not only_active
        and not refresh
        and autoswitch.config_flag("agy_list_cached_usage")
    )
    usage_cache = _read_usage_cache() if cached_list else {}
    live_query = fetch_usage and (not cached_list or active_profile is not None)
    cached_rows = 0
    empty_usage = gemini_usage.UsageSnapshot(
        None, None, None, None, None, None, None, None
    )
    rows: list[dict[str, str]] = []
    json_entries: list[JsonDict] = []
    # Reuse only identical snapshots within this invocation. Different tokens
    # still need their own check, even when their account identity matches.
    fetched: dict[str, tuple[gemini_usage.UsageSnapshot, str | None]] = {}
    restore_text = active_text
    spinner = Spinner("Fetching Antigravity usage…")
    try:
        with spinner if live_query else nullcontext():
            for index, ((profile_path, claims), status) in enumerate(zip(profile_claims, states), 1):
                name = profile_path.stem
                is_active = profile_path == active_profile
                usage = empty_usage
                if cached_list and not is_active:
                    usage = _cached_snapshot(name, usage_cache) or empty_usage
                    cached_rows += usage is not empty_usage
                elif fetch_usage:
                    spinner.update(
                        f"Fetching Antigravity usage… {DIM}({index}/{len(profile_claims)}){RESET} {MAGENTA}{name}{RESET}"
                    )
                    # {} (tokens gone from the store) fails activation → blank row.
                    profile_auth = _load_profile(profile_path) or {}
                    profile_text = json.dumps(profile_auth)
                    refreshed_text = None
                    if profile_text in fetched:
                        usage, refreshed_text = fetched[profile_text]
                    elif _write_cli_auth_text(profile_text):
                        usage = _validated_usage(
                            gemini_usage.fetch_usage(timeout=8), claims
                        )
                        if usage.error is None:
                            refreshed_text = _fold_back_text(
                                profile_auth, _read_active_auth_text()
                            )
                            fetched[profile_text] = usage, refreshed_text
                    # Keep autoswitch readings for aliases too, without another
                    # agy launch or writing their stale tokens into the keyring.
                    if usage is not empty_usage and usage.error is None:
                        _cache_snapshot(name, usage, probed=claims)
                    if refreshed_text is not None:
                        saved = {**profile_auth, **json.loads(refreshed_text)}
                        if usage.email:
                            saved["email"] = usage.email
                        if saved != profile_auth:  # skip a no-op store round-trip
                            _save_profile(profile_path, saved)
                        if is_active:
                            restore_text = json.dumps(saved)
                expires_text, expires_color = _list_expiry_status(claims)
                rows.append(
                    {
                        "profile": f"{GREEN}{BOLD}{name}{RESET}" if is_active else name,
                        "account": _identity_label(claims)
                        if claims
                        else usage.email or f"{RED}(unreadable){RESET}",
                        "account_id": _short_id(_string((claims or {}).get("account_id"))),
                        "plan": _plan_cell(usage.plan),
                        "gemini_5h": _usage_cell(usage.gemini_session),
                        "gemini_weekly": _usage_cell(usage.gemini_weekly),
                        "other_5h": _usage_cell(usage.other_session),
                        "other_weekly": _usage_cell(usage.other_weekly),
                        "usage_updated": gemini_usage.format_refreshed_at(usage),
                        "expires": f"{expires_color}{expires_text}{RESET}",
                        "status": status,
                    }
                )
                if json_output:
                    json_entries.append(
                        {
                            "name": name,
                            "active": is_active,
                            "usage": {
                                "gemini_session": usage_window_to_json(usage.gemini_session),
                                "gemini_weekly": usage_window_to_json(usage.gemini_weekly),
                                "other_session": usage_window_to_json(usage.other_session),
                                "other_weekly": usage_window_to_json(usage.other_weekly),
                                "refreshed_at": usage.refreshed_at,
                                "error": usage.error,
                            },
                            "no_quota_api": False,
                        }
                    )
    finally:
        if live_query:
            _restore_cli_auth(restore_text)

    if json_output:
        print(json.dumps(json_entries))
        return 0

    if only_active:
        print(f"{BOLD}Current Antigravity account{RESET}")
    else:
        print(f"{BOLD}Saved Antigravity profiles{RESET}  {DIM}({len(rows)}){RESET}")
    _print_accounts_table(rows)
    if cached_list:
        inactive_count = sum(p != active_profile for p, _ in profile_claims)
        if active_profile is not None:
            print(f"{DIM}" + i18n.t("list.agy.live_queried") + RESET)
        if cached_rows:
            missing = inactive_count - cached_rows
            if missing == 1:
                missing_note = i18n.t("list.agy.cached_missing.one", missing=missing)
            elif missing:
                missing_note = i18n.t("list.agy.cached_missing.many", missing=missing)
            else:
                missing_note = ""
            # A plain count reads cleaner than "5/5" when every inactive
            # account has a reading; the fraction only earns its place when
            # missing_note already says some don't.
            count = str(inactive_count) if not missing else f"{cached_rows}/{inactive_count}"
            print(
                f"{DIM}"
                + i18n.t(
                    "list.agy.cached_usage",
                    count=count,
                    missing_note=missing_note,
                    cmd=_REFRESH_CMD,
                )
                + RESET
            )
        elif inactive_count:
            print(f"{DIM}" + i18n.t("list.agy.cached_empty", cmd=_REFRESH_CMD) + RESET)
        if inactive_count:
            print(
                f"{DIM}"
                + i18n.t("list.agy.cached_toggle_off", cmd=_CACHE_TOGGLE_OFF_CMD)
                + RESET
            )
    elif fetch_usage and not only_active:
        print(f"{DIM}" + i18n.t("list.agy.live_usage_hint", cmd=_CACHE_TOGGLE_ON_CMD) + RESET)
    return 0


def cmd_switch(name: str) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        print()
        cmd_list()
        return 1

    active_text = _read_active_auth_text()
    if active_text is not None:
        # Fold CLI-rotated tokens into the outgoing profile before switching.
        outgoing_profile = _active_profile(active_text)
        if outgoing_profile is not None:
            _copy_active_auth_to(outgoing_profile)

    profile_auth = _load_profile(profile_file)
    if profile_auth is None:
        log_red(f"❌ Saved tokens for '{name}' are missing from the credential store")
        log_yellow(f"   Re-login with: agy-accounts login-switch {name}")
        return 1

    # Do not replace the shared keyring with a parked, expired account.
    # Google may reject a rotated refresh token, so check before activation.
    if _token_expired_or_soon(_claims_from_auth(profile_auth)):
        updated, error = _direct_refresh_auth(profile_auth)
        if updated is None:
            log_yellow(f"⚠️  Switch cancelled ({error}); the active login was preserved.")
            log_yellow(f"   Re-login or refresh with: agy-accounts login-switch {name}")
            return 1
        profile_auth = updated
        _save_profile(profile_file, updated)

    # Antigravity IDE can rewrite its keyring while this command runs.
    if _read_active_auth_text() != active_text:
        log_yellow("⚠️  agy changed its keyring login during the switch; retry.")
        return 1
    if not _write_cli_auth_text(json.dumps(profile_auth)):
        log_red("❌ Could not update the agy CLI keyring session")
        return 1
    _set_current_profile(profile_file)

    ok("Switched Antigravity profile to", name)
    print(f"{DIM}   agy will use this account on its next launch.{RESET}")
    print()
    return cmd_who()


def _pick(action: Callable[[str], int], verb: str) -> int:
    """Shared switch/remove picker: both commands render the same rows."""
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    if not profiles:
        log_yellow(f"⚠️  No saved Antigravity profiles available to {verb}.")
        return 1
    cache = _read_usage_cache()
    return choose_and_run(
        "an Antigravity",
        [
            (profile.stem, _identity_label(_read_claims(profile)),
             _plan_cell(snapshot.plan if (snapshot := _cached_snapshot(profile.stem, cache)) else None))
            for profile in profiles
        ],
        action,
        cancel_message=f"{verb.capitalize()} cancelled.",
        active=p.stem if (p := _active_profile()) else None,
    )


def cmd_switch_interactive() -> int:
    return _pick(cmd_switch, "switch")


def cmd_remove(name: str) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        return 1
    was_current = _marked_profile() == profile_file
    ps.delete(profile_file, _STORE_TOOL)
    if was_current:
        _current_profile_marker().unlink(missing_ok=True)
    ok("Removed Antigravity profile", name, bold=False)
    return 0


def cmd_remove_interactive() -> int:
    return _pick(cmd_remove, "remove")


def _refresh_one_profile(name: str, *, show_summary: bool = True) -> tuple[int, str | None]:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1, None
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        print()
        cmd_list()
        return 1, None

    # Fast path: one HTTPS POST to Google. Only a transient failure or
    # unresolvable client credentials falls through to the agy subprocess below.
    updated, error = _direct_refresh_profile(profile_file)
    if updated is not None:
        if show_summary:
            success_panel(
                "Refreshed Antigravity profile",
                name,
                _claims_lines(_read_claims(profile_file)),
                title=f"Profile: {name}",
            )
        return 0, None
    if _is_revoked_error(error):
        log_red(f"❌ Refresh token revoked/dead for {name}: {error}")
        log_yellow(f"   Re-login with: agy-accounts login-switch {name}")
        return 1, "revoked"
    if error != _NO_CLIENT_CREDENTIALS:
        log_yellow(f"⚠️  Direct Google refresh failed for {name} ({error}) — trying agy.")

    original_text = _read_active_auth_text()
    is_active = _active_profile(original_text) == profile_file
    profile_auth = _load_profile(profile_file)
    if profile_auth is None or not _write_cli_auth_text(json.dumps(profile_auth)):
        log_red(f"❌ Could not activate agy profile: {name}")
        return 1, "keyring"
    usage = _validated_usage(gemini_usage.fetch_usage(), _read_claims(profile_file))
    refreshed_text = (
        _fold_back_text(profile_auth, _read_active_auth_text())
        if usage.error is None
        else None
    )
    if usage.error is None and refreshed_text is None:
        log_yellow(f"⚠️  {name}: {_SLOT_TAKEN_NOTE}")
    if refreshed_text is not None:
        saved = {**profile_auth, **json.loads(refreshed_text)}
        if usage.email:
            saved["email"] = usage.email
        _save_profile(profile_file, saved)
        refreshed_text = json.dumps(saved)
    if is_active and refreshed_text is not None:
        _restore_cli_auth(refreshed_text)
    else:
        _restore_cli_auth(original_text)
    if usage.error:
        log_red(f"❌ agy could not refresh quota for {name}: {usage.error}")
        return 1, "agy"

    if show_summary:
        success_panel(
            "Refreshed Antigravity profile",
            name,
            _claims_lines(_read_claims(profile_file)),
            title=f"Profile: {name}",
        )
    return 0, None


def _refresh_all_profiles() -> int:
    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    if not profiles:
        log_yellow("⚠️  No saved Antigravity profiles to refresh.")
        return 0

    failed = []
    for profile_path in profiles:
        rc, kind = _refresh_one_profile(profile_path.stem)
        if rc != 0:
            failed.append(profile_path.stem)

    cmd_list()
    if failed:
        log_red(f"❌ agy refresh failed: {', '.join(failed)}")
        return 1
    ok(f"All {len(profiles)} profile(s) refreshed.")
    return 0


def _refresh_active_auth() -> int:
    active_text = _read_active_auth_text()
    if active_text is None:
        log_red("❌ No Antigravity CLI session found in the keyring")
        log_yellow("   Run: agy-accounts login-switch <profile_name>")
        return 1

    profile_path = _active_profile(active_text)

    # Fast path: refresh the live credential straight against Google, then fold
    # it back into its profile. Falls through to agy only when that can't run.
    updated, error = _direct_refresh_auth(json.loads(active_text))
    if updated is not None:
        if not _write_cli_auth_text(json.dumps(updated)):
            log_red("❌ Could not update the agy CLI keyring session")
            return 1
        if profile_path is not None:
            _save_profile(profile_path, {**_profile_base(profile_path), **updated})
            _set_current_profile(profile_path)
            details = (f"(synced back to profile: {profile_path.stem})",)
        else:
            log_yellow(
                "⚠️  No unambiguous current profile — run: agy-accounts switch <name>"
            )
            details = ()
        success_panel(
            "Refreshed active Antigravity auth.",
            None,
            _claims_lines(_claims_from_auth(updated)),
            title="Current Auth Claims",
            details=details,
        )
        return 0
    if _is_revoked_error(error):
        log_red(f"❌ Refresh token revoked/dead: {error}")
        log_yellow("   Re-login with: agy-accounts login-switch <profile_name>")
        return 1
    if error != _NO_CLIENT_CREDENTIALS:
        log_yellow(f"⚠️  Direct Google refresh failed ({error}) — trying agy.")

    claims = _read_claims(profile_path) if profile_path is not None else None
    usage = _validated_usage(gemini_usage.fetch_usage(), claims)
    if usage.error:
        if usage.error == "re-login required":
            _restore_cli_auth(active_text)
        log_red(f"❌ agy refresh failed: {usage.error}")
        return 1
    refreshed_text = _fold_back_text(json.loads(active_text), _read_active_auth_text())

    if refreshed_text is None:
        log_yellow(f"⚠️  {_SLOT_TAKEN_NOTE}")
        details = ()
    elif profile_path is not None:
        saved = {**_profile_base(profile_path), **json.loads(refreshed_text)}
        if usage.email:
            saved["email"] = usage.email
        _save_profile(profile_path, saved)
        _set_current_profile(profile_path)
        details = (f"(synced back to profile: {profile_path.stem})",)
    else:
        log_yellow(
            "⚠️  No unambiguous current profile — run: agy-accounts switch <name>"
        )
        details = ()

    success_panel(
        "Refreshed active Antigravity auth.",
        None,
        _claims_lines(_claims_from_text(refreshed_text or active_text)),
        title="Current Auth Claims",
        details=details,
    )
    return 0


def cmd_refresh(target: str | None) -> int:
    if target == "--all":
        return _refresh_all_profiles()
    if target is None:
        return _refresh_active_auth()
    return _refresh_one_profile(target)[0]


def cmd_sync() -> int:
    active_text = _read_active_auth_text()
    if active_text is None:
        log_red("❌ No Antigravity CLI session found in the keyring")
        log_yellow("   Run: agy-accounts login-switch <profile_name>")
        return 1

    profile_path = _active_profile(active_text)
    if profile_path is None:
        log_red("❌ No unambiguous current profile.")
        log_yellow("   Select it first with: agy-accounts switch <name>")
        return 1

    _copy_active_auth_to(profile_path)
    _set_current_profile(profile_path)
    success_panel(
        "Synced active auth → profile",
        profile_path.stem,
        _claims_lines(_read_claims(profile_path)),
        title=f"Profile: {profile_path.stem}",
    )
    return 0


def _terminate_login(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def cmd_login_switch(name: str) -> int:
    if not ensure_tool("agy"):
        return 1
    if _profile_file(name) is None:
        return 1
    try:
        help_result = subprocess.run(
            ["agy", "--help"], capture_output=True, encoding="utf-8", errors="replace", timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        log_red("❌ Could not read agy help to start the login flow.")
        return 1
    standalone_login = bool(re.search(r"^\s*login[ \t]+", help_result.stdout + "\n" + help_result.stderr, re.M))
    command = ["agy", "login"] if standalone_login else ["agy"]
    outgoing_text = _read_active_auth_text()
    outgoing_profile = _active_profile(outgoing_text)
    if outgoing_profile is not None:
        _copy_active_auth_to(outgoing_profile)
    outgoing_key = _token_key_from_auth(json.loads(outgoing_text)) if outgoing_text else None
    _delete_cli_auth()
    print(
        f"{DIM}Launching the official agy login. Complete browser sign-in; the profile will save automatically.{RESET}"
    )
    # The IDE can restore the outgoing token. The old TUI may remain open after
    # login, while the standalone command reports completion through its exit code.
    new_auth_text = None
    deadline = time.monotonic() + _LOGIN_TIMEOUT_SECONDS
    try:
        login = subprocess.Popen(command)
    except OSError:
        _restore_cli_auth(outgoing_text)
        log_red("❌ Could not launch agy for login.")
        return 1
    try:
        while True:
            agy_exit = login.poll()
            if agy_exit not in (None, 0):
                break
            if not standalone_login or agy_exit == 0:
                candidate = _read_active_auth_text()
                if candidate is not None:
                    candidate_key = _token_key_from_auth(json.loads(candidate))
                    if candidate_key is not None and candidate_key != outgoing_key:
                        new_auth_text = candidate
                        break
            if agy_exit is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
    except KeyboardInterrupt:
        _terminate_login(login)
        _restore_cli_auth(outgoing_text)
        log_yellow("Login cancelled. Your previous agy session was restored.")
        return 130

    _terminate_login(login)
    if new_auth_text is not None:
        return _save_profile_auth(name, new_auth_text)

    _restore_cli_auth(outgoing_text)
    log_red("❌ Login did not produce a new Antigravity session.")
    log_yellow(
        f"   Close other Antigravity sessions and retry, or sign in via the IDE and run: agy-accounts save {name}"
    )
    return agy_exit or 1


def _worst_window(
    snapshot: gemini_usage.UsageSnapshot, *, after: float | None = None
) -> UsageWindow | None:
    """The fullest of *snapshot*'s windows — None when none of them read.

    The account is throttled as soon as any one window runs out, so the
    fullest window is the one that decides whether it is time to move. The
    whole window rather than its percentage, because its own reset time is
    when that verdict expires — which is what the usage cache stores with it.
    """
    windows = [
        window
        for window in (
            snapshot.gemini_weekly,
            snapshot.gemini_session,
            snapshot.other_weekly,
            snapshot.other_session,
        )
        if window is not None and (after is None or window.reset_time is None or window.reset_time > after)
    ]
    return max(windows, key=lambda window: window.percentage, default=None)


def _live_used_pct(snapshot: gemini_usage.UsageSnapshot) -> int | None:
    """Worst used percentage across *snapshot*'s windows — None when unknown."""
    window = _worst_window(snapshot)
    return None if window is None else window.percentage


# ── usage cache ───────────────────────────────────────────────────────────
# Only the LIVE agy session answers quota questions, so every reading costs an
# `agy` launch and a turn in the shared credential slot. Whoever paid for one
# (`list`, an autoswitch probe, the active-account check) leaves it here, so a
# later run can rank candidates it is not allowed to probe. Percentages and
# reset times only — no credentials.


def _usage_cache_file() -> Path:
    return _antigravity_dir() / "usage-cache.json"


def _read_usage_cache() -> JsonDict:
    try:
        cache = json.loads(_usage_cache_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _cache_snapshot(
    name: str, snapshot: gemini_usage.UsageSnapshot, *, probed: Claims | None = None
) -> UsageWindow | None:
    """Cache the probe and return its fullest window only if the profile still matches."""
    window = _worst_window(snapshot)
    if snapshot.error is not None or window is None:
        return None

    def pack(window: UsageWindow | None) -> JsonDict | None:
        if window is None:
            return None
        return {
            "percentage": window.percentage,
            "reset_time": window.reset_time,
            "window_minutes": window.window_minutes,
        }

    profile = _profile_file(name)
    identity = _identity_key(_read_claims(profile)) if profile is not None else None
    if probed is not None and _identity_key(probed) != identity:
        return None
    cache = _read_usage_cache()
    cache[name] = {
        "identity": identity,
        "used": window.percentage,
        "reset_time": window.reset_time,
        "at": int(time.time()),
        "snapshot": {
            "gemini_weekly": pack(snapshot.gemini_weekly),
            "gemini_session": pack(snapshot.gemini_session),
            "other_weekly": pack(snapshot.other_weekly),
            "other_session": pack(snapshot.other_session),
            "email": snapshot.email,
            "plan": snapshot.plan,
            "refreshed_at": snapshot.refreshed_at,
        },
    }
    try:
        atomic_write_json(_usage_cache_file(), cache)
    except OSError:
        pass
    return window


def _cached_snapshot(
    name: str, cache: JsonDict
) -> gemini_usage.UsageSnapshot | None:
    """A saved list result, or ``None`` when it is missing or malformed."""
    entry = cache.get(name)
    saved = entry.get("snapshot") if isinstance(entry, dict) else None
    if not isinstance(saved, dict):
        return None
    profile = _profile_file(name)
    identity = _identity_key(_read_claims(profile)) if profile is not None else None
    if identity is None or entry.get("identity") != identity:
        return None

    def unpack(value: object) -> UsageWindow | None:
        if not isinstance(value, dict):
            return None
        percentage = value.get("percentage")
        reset_time = value.get("reset_time")
        minutes = value.get("window_minutes")
        if (
            not isinstance(percentage, int)
            or isinstance(percentage, bool)
            or not 0 <= percentage <= 100
            or (reset_time is not None and not isinstance(reset_time, int))
            or (minutes is not None and not isinstance(minutes, int))
        ):
            return None
        return UsageWindow(percentage, reset_time, minutes)

    refreshed_at = saved.get("refreshed_at")
    if not isinstance(refreshed_at, int) or isinstance(refreshed_at, bool):
        return None
    return gemini_usage.UsageSnapshot(
        unpack(saved.get("gemini_weekly")),
        unpack(saved.get("gemini_session")),
        unpack(saved.get("other_weekly")),
        unpack(saved.get("other_session")),
        _string(saved.get("email")),
        _string(saved.get("plan")),
        refreshed_at,
        None,
    )


def _cached_used_pct(name: str, cache: JsonDict) -> int | None:
    """*name*'s last known used percentage, or None when nothing is known.

    A reading ages in one direction only: a profile nobody activated cannot
    have spent more quota since it was taken, so the stored percentage holds
    as a lower bound until its window resets — after which that window starts
    empty again.
    """
    entry = cache.get(name)
    if not isinstance(entry, dict):
        return None
    used = entry.get("used")
    if not isinstance(used, int) or isinstance(used, bool):
        return None
    reset = entry.get("reset_time")
    # ponytail: assumes this machine is the only one spending the quota — a
    # second machine using the account would make this read low until the next
    # real probe corrects it. Upgrade path: shorten the trusted age.
    snapshot = _cached_snapshot(name, cache)
    if "identity" in entry:
        if snapshot is None:
            return None
    else:
        # Legacy summaries only have a seconds-resolution timestamp.
        profile = _profile_file(name)
        at = entry.get("at")
        if profile is not None and profile.is_file() and (
            not isinstance(at, int) or int(profile.stat().st_mtime) > at
        ):
            return None
    now = time.time()
    if isinstance(reset, int) and now >= reset:
        # Only the fullest window reset. Older summary-only entries have no others to check.
        remaining = _worst_window(snapshot, after=now) if snapshot else None
        return remaining.percentage if remaining else 0
    return used


def cached_usage_windows() -> dict[str, dict[str, UsageWindow]]:
    """Every saved profile's last cached per-window reading, by profile name.

    Local file reads only. Unlike :func:`cmd_list`'s live path this never
    activates a profile, so it never writes the shared CLI credential slot —
    which is what lets a background caller (the quota-reset check) read agy
    usage without perturbing whichever account is currently live. The trade:
    readings are only as fresh as the last real probe (`agy-accounts list`,
    `list --refresh`, or an autoswitch probe) left in the cache.
    """
    account_dir = _account_dir()
    if not account_dir.is_dir():
        return {}
    cache = _read_usage_cache()
    windows_by_profile: dict[str, dict[str, UsageWindow]] = {}
    for profile_path in sorted(account_dir.glob("*.json")):
        snapshot = _cached_snapshot(profile_path.stem, cache)
        if snapshot is None:
            continue
        windows = {
            "gemini_session": snapshot.gemini_session,
            "gemini_weekly": snapshot.gemini_weekly,
            "other_session": snapshot.other_session,
            "other_weekly": snapshot.other_weekly,
        }
        present = {key: w for key, w in windows.items() if w is not None}
        if present:
            windows_by_profile[profile_path.stem] = present
    return windows_by_profile


def _blind_candidate(name: str, active: Path | None) -> bool:
    """Whether *name* is worth a blind switch — local file reads, no network.

    A blind switch has no quota to rank candidates by, so it takes them in name
    order: without this, the first name wins even when it cannot possibly help.
    Rejected are the profile that cannot become live at all (a foreign or
    truncated credential blob — ``_write_cli_auth_text`` would refuse it), the
    one whose token can no longer be refreshed (live for one request, then
    dead), and a second profile of the *same* Google account as the exhausted
    one, which shares the very quota being escaped.
    """
    profile = _profile_file(name)
    claims = _read_claims(profile) if profile is not None else None
    if claims is None or claims.get("malformed") or not claims.get("refreshable"):
        return False
    active_identity = _identity_key(_read_claims(active)) if active is not None else None
    return active_identity is None or _identity_key(claims) != active_identity


def _antigravity_ide_running() -> bool:
    """Whether an Antigravity IDE process is up — a read-only process query.

    The IDE re-writes the keyring session instantly and has no programmatic
    resume, so a switch made while it runs must degrade to manual-restart
    (docs/autoswitch-hot-reload-spike.md, agy section, footnote 2). Never
    signals, kills or otherwise touches a process: pgrep only reads the process
    table. Fails CLOSED — with no way to look, assume the IDE is there.
    """
    # ponytail: matches the macOS .app bundle path; widen if the IDE ships
    # under a different process name elsewhere.
    if not have("pgrep"):
        return True
    try:
        result = subprocess.run(
            ["pgrep", "-f", "Antigravity.app"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return True
    return result.returncode == 0


def _slot_readers_running() -> bool:
    """Whether anything but us might read the shared credential slot right now.

    Reading a saved profile's quota means making it live for a moment, so it is
    safe exactly while nothing else holds that slot: no Antigravity IDE, no
    `agy` process. Read-only — pgrep only looks at the process table. Fails
    CLOSED: with no way to look, assume there is a reader.

    Note this is True on the Stop-hook path: the agy session whose end fired
    the hook is still up, and is itself a reader. Probing is therefore the
    timer's job, and the hook falls back to the cache.
    """
    if _antigravity_ide_running():
        return True
    if not have("pgrep"):
        return True
    try:
        result = subprocess.run(
            ["pgrep", "-x", "agy"], capture_output=True, text=True, check=False
        )
    except OSError:
        return True
    return result.returncode == 0


def _probe_saved_profile(name: str, restore_text: str | None) -> UsageWindow | None:
    """Read a *saved* profile's quota by making it live only for the read.

    The credential slot is written, queried through a throwaway `agy`, and
    restored in a ``finally``. Restoring per probe rather than once at the end
    is what keeps the real switch that may follow from being rolled back. The
    caller must have established that nothing else is reading the slot
    (:func:`_slot_readers_running`).
    """
    profile = _profile_file(name)
    if profile is None or not profile.is_file():
        return None
    claims = _read_claims(profile)
    profile_auth = _load_profile(profile)
    if profile_auth is None or not _write_cli_auth_text(json.dumps(profile_auth)):
        return None
    try:
        snapshot = _validated_usage(gemini_usage.fetch_usage(timeout=8), claims)
    finally:
        _restore_cli_auth(restore_text)
    return _cache_snapshot(name, snapshot, probed=claims)


def _autoswitch_resume() -> bool:
    """Start a NEW agy CLI session continuing the last conversation.

    A "restart" here is only ever an addition: `agy --continue`
    (docs/autoswitch-hot-reload-spike.md, agy section) opens a fresh process
    that picks up the previous conversation. No running process is signalled,
    terminated or otherwise touched. Only reached on the auto-restart rung,
    which autoswitch.build_restart withholds from an unattended run and from
    one with the Antigravity IDE up.
    """
    if not have("agy"):
        log_yellow("⚠️  agy is not on PATH — cannot resume the session automatically.")
        return False
    return subprocess.run(["agy", "--continue"]).returncode == 0


def cmd_autoswitch() -> int:
    """Move off the active account when its quota runs out.

    Antigravity answers quota questions only for the session that is *live*, so
    reading a candidate's quota means writing its credential into the single
    shared slot a running agy reads. That is safe exactly while nothing else
    holds that slot, which splits this into two modes:

    * nothing running — every candidate is measured for real, the slot restored
      after each read, and the switch goes to a verified account.
    * something running — nothing is swapped. Candidates are ranked by the last
      reading taken for them (:func:`_cached_used_pct`), and only a candidate
      nothing at all is known about needs the blind ``agy_blind_switch``
      leap-of-faith it was always gated on.
    """
    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    active = _active_profile()
    # config_flag, not bool(): a hand-edited `"agy_blind_switch": "false"`
    # is a truthy string, and this gate must fail closed on anything odd.
    blind = autoswitch.config_flag("agy_blind_switch")
    cache = _read_usage_cache()
    # Evaluated once, up front: a probe of our own spawns `agy`, which would
    # otherwise look like somebody else's reader to every later candidate.
    live_reader = _slot_readers_running()
    restore_text = None if live_reader else _read_active_auth_text()
    probe_error: list[str] = []
    readings: dict[str, int] = {}

    def probe(name: str) -> UsageWindow | None:
        if active is not None and name == active.stem:
            claims = _read_claims(active)
            snapshot = _validated_usage(gemini_usage.fetch_usage(timeout=8), claims)
            if snapshot.error:
                probe_error.append(snapshot.error)
                return None
            return _cache_snapshot(name, snapshot, probed=claims)
        if not _blind_candidate(name, active):
            return None
        if live_reader:
            cached = _cached_used_pct(name, cache)
            if cached is None:
                return UsageWindow(0, None, None) if blind else None
            readings[name] = cached
            return UsageWindow(cached, None, None)
        window = _probe_saved_profile(name, restore_text)
        if window is None:
            return None
        readings[name] = window.percentage
        return window

    def switch(name: str) -> bool:
        # cmd_switch falls back to cmd_list() when the profile file is gone,
        # and cmd_list activates every saved profile in turn to read its quota
        # — a keychain hijack nobody asked for. The target can disappear during
        # the quota fetches (a concurrent `remove`), so re-check here rather
        # than let it reach that branch.
        profile = _profile_file(name)
        if profile is None or not profile.is_file():
            log_red(f"❌ Profile disappeared before the switch: {name}")
            return False
        return cmd_switch(name) == 0

    # SAFETY: no terminal, no restart — build_restart hands back None for a
    # non-interactive run, so an unattended timer poll spawns nothing.
    interactive = sys.stdout.isatty()
    outcome = autoswitch.run_autoswitch(
        # "agy", not "antigravity" — the engine keys PROVIDER_VERDICTS and its
        # IDE-running downgrade off this exact string.
        "agy",
        [profile.stem for profile in profiles],
        active.stem if active is not None else None,
        probe,
        switch,
        autoswitch.build_restart(
            "agy",
            _autoswitch_resume,
            interactive=interactive,
            # Asked only when the answer can still change something: an
            # unattended run is pinned to manual-restart anyway, and scanning
            # the process table costs a process.
            agy_ide_running=interactive and _antigravity_ide_running(),
        ),
    )
    _render_autoswitch(
        outcome,
        probe_error,
        others=len(profiles) - 1,
        blind=blind,
        readings=readings,
    )
    return 1 if outcome.reason == "switch_failed" else 0


def _render_autoswitch(
    outcome: autoswitch.SwitchOutcome,
    probe_error: list[str],
    *,
    others: int,
    blind: bool,
    readings: dict[str, int],
) -> None:
    """Say on the terminal what the engine just decided, and why."""
    name = outcome.from_profile or "—"
    if outcome.reason == "disabled":
        log_yellow("⚠️  Auto-switching is off.")
        print(
            f"{DIM}   Turn it on with \"enabled\": true in "
            f"{autoswitch.config_path()}{RESET}"
        )
    elif outcome.reason == "no_active":
        print_no_active_account("Antigravity", "agy-accounts")
    elif outcome.reason == "unknown":
        detail = probe_error[0] if probe_error else "no quota data returned"
        log_yellow(f"⚠️  Could not read {name}'s quota: {detail}")
    elif outcome.reason == "below_threshold":
        ok(f"{name} is at {outcome.used_pct}% used — nothing to switch.")
    elif outcome.reason == "no_candidate":
        log_yellow(f"⚠️  {name} is at {outcome.used_pct}% used.")
        if others < 1:
            print(f"{DIM}   No other saved Antigravity profile to switch to.{RESET}")
        elif readings:
            # Measured, not guessed: say so with the numbers, so "wait for the
            # reset" is advice the user can actually check.
            measured = ", ".join(
                f"{profile} {used}%"
                for profile, used in sorted(readings.items(), key=lambda row: row[1])
            )
            print(
                f"{DIM}   Every readable alternative is over the threshold "
                f"too: {measured}.{RESET}"
            )
            if len(readings) < others:
                print(
                    f"{DIM}   The rest could not take over — check them with: "
                    f"agy-accounts list{RESET}"
                )
        elif blind:
            # Blind mode is already on, so pointing at the setting would send
            # the user in a circle: what is left out is every profile that
            # cannot take over (see _blind_candidate).
            print(
                f"{DIM}   Every other profile is unusable — malformed, needing "
                f"a re-login, or the same account.{RESET}"
            )
            print(f"{DIM}   Check them with: agy-accounts list{RESET}")
        else:
            print(
                f"{DIM}   agy reports quota only for the live session — "
                f"cannot verify candidate quota, skipping.{RESET}"
            )
            print(
                f"{DIM}   Set \"agy_blind_switch\": true in "
                f"{autoswitch.config_path()} to switch anyway.{RESET}"
            )
    elif outcome.reason == "switch_failed":
        log_red(f"❌ {outcome.error}")
    else:
        log_yellow(
            f"⚠️  {outcome.to_profile}'s own quota was NOT verified before "
            f"switching — agy only reports quota for the live session."
        )
        if outcome.restarted is not True:
            # The switch already happened; a restart that never ran (unattended
            # poll, IDE running) or failed must not undo that — hand the session
            # back to the user instead of reporting a failure.
            log_yellow(
                autoswitch.manual_restart_message(
                    "agy", outcome.from_profile or "?", outcome.to_profile or "?"
                )
            )


def cmd_api_schema() -> int:
    """Field paths and JSON types of the live session's two agy RPC replies.

    agy's local API is undocumented, so this is the closest thing to a spec a
    watcher can diff day to day. Values are never printed: no email, name or
    quota number leaves this process. Reads the live keyring session only —
    no profile is ever made live for it."""
    payloads, error = gemini_usage.fetch_payloads()
    result: JsonDict = {
        "agy_version": gemini_usage.agy_version(),
        "buckets": [],
        "error": error,
        "methods": {},
        "parsed": {},
        "watched": {m: list(f) for m, f in gemini_usage.WATCHED_FIELDS.items()},
    }
    if payloads is not None:
        summary, status = payloads
        result["methods"] = {
            gemini_usage.SUMMARY_METHOD: gemini_usage.payload_schema(summary),
            gemini_usage.STATUS_METHOD: gemini_usage.payload_schema(status),
        }
        result["parsed"] = gemini_usage.parsed_fields(summary, status)
        result["buckets"] = gemini_usage.bucket_catalog(summary)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if error is None else 1


# ── entry point ───────────────────────────────────────────────────────────


@quiet_keyboard_interrupt
def main(argv: list[str] | None = None) -> int:
    argv = normalize_command_argv(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(format_help(i18n.t("help.agy", default=HELP)))
        return 0

    # `config` edits the shared ~/.ai-accounts/config.json, not anything
    # credential-store backed — handle it before the keyring gate so it works on
    # every platform, same as every other ai-accounts CLI.
    if argv[0] == "config":
        return cm.cmd_config(argv[1:], prog="agy-accounts")

    # Every other command has to reach the slot the live `agy` session lives in:
    # macOS Keychain, Windows Credential Manager, or Linux Secret Service. Only
    # the last one needs a binary we might not have.
    reachable, reason = go_keyring_available()
    if not reachable:
        log_red("❌ agy-accounts needs access to the OS credential store.")
        log_yellow(f"   {reason}")
        return 1

    command, *rest = argv

    if command in ("who", "current"):
        return cmd_who()
    if command == "save":
        return cmd_save(rest[0] if rest else None)
    if command == "list":
        json_output = "--json" in rest
        list_rest = [arg for arg in rest if arg != "--json"]
        if list_rest and list_rest != ["--refresh"]:
            log_red("Usage: agy-accounts list [--refresh] [--json]")
            return 1
        return cmd_list(refresh=bool(list_rest), json_output=json_output)
    if command == "usage":
        return cmd_list(only_active=True, json_output="--json" in rest)
    if command == "switch":
        if not rest:
            return cmd_switch_interactive()
        return cmd_switch(rest[0])
    if command == "remove":
        return cmd_remove(rest[0]) if rest else cmd_remove_interactive()
    if command == "refresh":
        return cmd_refresh(rest[0] if rest else None)
    if command == "sync":
        return cmd_sync()
    if command == "autoswitch":
        return cmd_autoswitch()
    if command == "api-schema":
        return cmd_api_schema()
    if command == "login-switch":
        if not rest:
            log_red("Usage: agy-accounts login-switch <profile_name>")
            return 1
        return cmd_login_switch(rest[0])

    log_unknown_command(command, (*ACCOUNT_COMMANDS, "api-schema"))
    print(format_help(i18n.t("help.agy", default=HELP)))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
