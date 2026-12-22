"""codex-accounts — manage multiple Codex CLI login profiles.

Python port of the zsh ``codex_account_manager`` block, redesigned with a
color-coded, tabular terminal UI so accounts are easy to tell apart at a
glance (which profile is saved, which one is currently active, when a
token expires). Never prints raw tokens — only decoded, non-secret claims.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import autoswitch, i18n, profile_secrets, usage_cache, usage_format
from . import config_menu as cm
from ._present import (
    _ANSI_RE as _ANSI_RE,
)
from ._present import (
    RESET_COLUMNS,
    RESET_OPTIONAL_COLUMNS,
    accounts_table,
    choose_and_run,
    expiry_status,
    format_help,
    ok,
    panel,
    reset_voucher_cells,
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
    atomic_write_json,
    email_local_part,
    ensure_tool,
    fetch_parallel,
    has_control_chars,
    have,
    keychain_read,
    keychain_write,
    log_red,
    log_unknown_command,
    log_yellow,
    normalize_command_argv,
    oauth_token_refresh,
    plan_tier_color,
    quiet_keyboard_interrupt,
    resolve_account_dir,
)

# ChatGPT display tiers, low → high (Free is left uncolored by the caller).
_PLAN_TIERS = ("plus", "pro", "business")
_PLAN_LABELS = {"team": "Business", "self_serve_business_prolite": "Business Premium"}

# Saved-profile secrets kept in the OS credential store (profile_secrets). The
# refresh token is listed FIRST: its fingerprint identifies the profile.
_SECRET_FIELDS = ("tokens.refresh_token", "tokens.access_token", "tokens.id_token", "OPENAI_API_KEY")
# Decoded non-secret claims (email, plan, expiry…) kept in the profile file.
_CLAIMS_KEY = "_claims"
_CLAIMS_REVISION = 2

HELP = """codex-accounts — manage multiple Codex CLI login profiles

USAGE
  codex-accounts who                   Show the current logged-in Codex account
  codex-accounts current               Alias for `who`
  codex-accounts save [<name>]         Save the current login as a reusable profile;
                                       no name = derive from active account's email
  codex-accounts list [--json]         List profiles with usage (never refreshes tokens);
                                       --json prints one JSON array instead of the table
  codex-accounts usage [--json]        Show only the active account's usage row;
                                       --json prints one JSON array instead of the table
  codex-accounts switch [<name>]       Switch by name; no name = interactive picker
  codex-accounts autoswitch            Switch away from the active profile if it is
                                       low on quota (see ~/.ai-accounts/config.json)
  codex-accounts remove [<name>]       Delete a saved profile; no name = interactive picker
  codex-accounts refresh [<name>]      Refresh tokens via OAuth (no browser, no logout);
                                       no name = refresh active auth + sync it back
  codex-accounts refresh --all         Refresh every saved profile
  codex-accounts sync                  Copy the active auth back to its matching profile
  codex-accounts login-switch <name>   Isolated codex login + save as <name>
  codex-accounts config                Interactive config menu shared by every ai-accounts CLI
  codex-accounts config get [key]      Print the shared auto-switch config (or one key)
  codex-accounts config set <k> <v>    Set one shared config key (rejects unknown keys)
  codex-accounts update | --update     Update to the latest release (no prompts)
  codex-accounts -h | --help | help    Show this help

EXAMPLES
  codex-accounts login-switch personal
  codex-accounts login-switch work
  codex-accounts list
  codex-accounts switch
  codex-accounts switch personal
  codex-accounts refresh --all
  codex-accounts who

Profiles live under ~/.ai-accounts/codex/accounts/<name>.json (override with
$CODEX_ACCOUNT_DIR); a store at the old ~/.codex/accounts location is moved
there automatically.
Treat that directory as sensitive — a profile's Codex auth tokens live in
the OS credential store when one is available, or inline as a plaintext
fallback otherwise.
"""


# ── paths ─────────────────────────────────────────────────────────────────

def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def _store_paths() -> tuple[str, Path, Path]:
    """(env override, default, legacy) of the profile store; also read by migrations."""
    return (
        "CODEX_ACCOUNT_DIR",
        Path.home() / ".ai-accounts" / "codex" / "accounts",
        _codex_home() / "accounts",
    )


def _account_dir() -> Path:
    return resolve_account_dir(*_store_paths())


def _auth_file() -> Path:
    return Path(os.environ.get("CODEX_AUTH_JSON", str(_codex_home() / "auth.json")))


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


def _backup_dir() -> Path:
    return _account_dir().parent / "backups"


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


# ── macOS keychain mirror ───────────────────────────────────────────────────
# Modern Codex CLI stores its OAuth credentials in the login keychain and reads
# them in preference to auth.json (only falling back to the file when the item
# is absent). So a switch that rewrites only auth.json is silently ignored by
# codex. We mirror every active-auth write into that keychain item, matching the
# derivation codex uses: service "Codex Auth", account "cli|<first-16-hex of
# sha256(realpath(CODEX_HOME))>". Verified against cockpit-core codex_account.rs.

_KEYCHAIN_SERVICE = "Codex Auth"


def _keychain_account() -> str | None:
    """Keychain account name codex derives from the resolved CODEX_HOME.
    None off macOS (no keychain-backed store there)."""
    if platform.system() != "Darwin":
        return None
    try:
        resolved = os.path.realpath(_codex_home())
    except OSError:
        resolved = str(_codex_home())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()
    return f"cli|{digest[:16]}"


def _read_keychain_auth() -> str | None:
    """Return the keychain-stored auth JSON string, or None if absent/off-macOS."""
    account = _keychain_account()
    return None if account is None else keychain_read(_KEYCHAIN_SERVICE, account)


def _write_keychain_auth(content: str) -> bool:
    """Update the keychain item's secret in place. Returns True on success."""
    account = _keychain_account()
    return False if account is None else keychain_write(_KEYCHAIN_SERVICE, account, content)


def _is_default_auth(auth_path: Path) -> bool:
    """True when auth_path is the codex-managed active auth (CODEX_HOME/auth.json)."""
    return auth_path == _codex_home() / "auth.json"


def _mirror_active_auth_to_keychain(auth_path: Path) -> bool:
    """Mirror the active auth.json into codex's keychain item so codex actually
    picks up the switch. Best-effort and *update-only*: we never fabricate a
    keychain credential store codex wasn't already using — if no item exists,
    auth.json is authoritative and we leave the keychain untouched."""
    if not _is_default_auth(auth_path) or _keychain_account() is None:
        return True
    if _read_keychain_auth() is None:
        return True  # codex isn't keychain-backed here; auth.json is the source of truth
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    # Compact, newline-free JSON — matches codex/cockpit and avoids `security`
    # storing a value that reads back hex-encoded.
    content = json.dumps(auth, separators=(",", ":"))
    if not _write_keychain_auth(content):
        log_yellow(
            "⚠️  Could not update the macOS keychain; codex may keep using the "
            "previous account until its next login."
        )
        return False
    return True


# ── JWT claim decoding (no raw tokens ever printed) ─────────────────────────

def _decode_jwt_payload(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    try:
        payload = token.split(".")[1]
        padded = payload.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        return json.loads(base64.b64decode(padded).decode("utf-8"))
    except Exception:
        return None


def _find_deep(obj, keys: tuple[str, ...]):
    if not isinstance(obj, dict):
        return None
    for key in keys:
        value = obj.get(key)
        if value not in (None, ""):
            return value
    for value in obj.values():
        found = _find_deep(value, keys)
        if found not in (None, ""):
            return found
    return None


def _format_unix_time(value) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _claims_from_auth(auth: dict) -> dict:
    """Extract non-secret account claims from a parsed Codex auth object."""
    tokens = auth.get("tokens") or {}
    # access_token expires in days; id_token expires in ~1 hour (identity-only).
    # Prefer access_token so the displayed expiry reflects when re-login is actually needed.
    jwt = (
        tokens.get("access_token")
        or auth.get("access_token")
        or tokens.get("id_token")
        or auth.get("id_token")
    )
    claims = _decode_jwt_payload(jwt) or {}

    identity_claims = _decode_jwt_payload(tokens.get("id_token") or auth.get("id_token")) or {}
    exp = claims.get("exp")
    return {
        "email": _find_deep(claims, ("email", "preferred_username", "upn"))
        or _find_deep(identity_claims, ("email", "preferred_username", "upn")),
        "name": _find_deep(claims, ("name", "given_name"))
        or _find_deep(identity_claims, ("name", "given_name")),
        # Raw plan code from the https://api.openai.com/auth namespace.
        "plan": _find_deep(claims, ("chatgpt_plan_type",))
        or _find_deep(identity_claims, ("chatgpt_plan_type",)),
        "account_id": tokens.get("account_id")
        or auth.get("account_id")
        or _find_deep(claims, ("chatgpt_account_id", "account_id", "accountId"))
        or _find_deep(identity_claims, ("chatgpt_account_id", "account_id", "accountId"))
        or claims.get("sub"),
        "organization_id": tokens.get("organization_id")
        or auth.get("organization_id")
        or _find_deep(claims, ("organization_id", "org_id")),
        "issuer": claims.get("iss"),
        "expires_epoch": exp,
        "expires_str": _format_unix_time(exp),
    }


def _claims_from_text(text: str) -> dict | None:
    """Claims from a raw auth-JSON string (e.g. a keychain secret). None if unparseable."""
    try:
        return _claims_from_auth(json.loads(text))
    except Exception:
        return None


def _stored_claims(auth: dict) -> dict:
    """The decoded, non-secret claims a profile file keeps next to its
    ``_secrets`` marker, so list/who/matching never need the store."""
    claims = _claims_from_auth(auth)
    claims["_revision"] = _CLAIMS_REVISION
    claims.pop("expires_str", None)  # derived from expires_epoch on read
    return claims


def _parse_auth(text: str | None) -> dict | None:
    try:
        auth = json.loads(text) if text is not None else None
    except ValueError:
        return None
    return auth if isinstance(auth, dict) else None


def _load_profile(path: Path) -> dict | None:
    """A saved profile as full vendor-format auth (tokens included).

    Reads the credential store; a legacy plaintext profile is migrated here on
    first read (see ``profile_secrets.load``) and then gets its claims block, so
    later metadata-only reads still know the account. None when unreadable or
    its store entry is gone.
    """
    auth = profile_secrets.load(path, "codex", _SECRET_FIELDS)
    if auth is None:
        return None
    cached = auth.pop(_CLAIMS_KEY, None)
    if not isinstance(cached, dict) or cached.get("_revision") != _CLAIMS_REVISION:
        meta = profile_secrets.load_metadata(path)
        if meta is not None and profile_secrets.SECRETS_KEY in meta and meta.get(_CLAIMS_KEY) == cached:
            meta[_CLAIMS_KEY] = _stored_claims(auth)
            try:
                atomic_write_json(path, meta)
            except OSError:
                pass  # claims are re-derived next load
    return auth


def _save_profile(path: Path, auth: dict) -> None:
    """Tokens to the credential store, metadata + claims to *path* (0600)."""
    auth = {k: v for k, v in auth.items() if k != _CLAIMS_KEY}
    profile_secrets.save(path, "codex", {**auth, _CLAIMS_KEY: _stored_claims(auth)}, _SECRET_FIELDS)


def _write_vendor_auth(auth_path: Path, auth: dict) -> None:
    """Write codex's own auth.json (0600, atomic) — never our metadata keys."""
    atomic_write_json(auth_path, {k: v for k, v in auth.items() if k != _CLAIMS_KEY})


def _activate_profile_auth(auth_path: Path, auth: dict) -> bool:
    """Publish one auth snapshot to Codex's keychain and file safely.

    A keychain-backed CLI reads the keychain first; never overwrite auth.json
    if the keychain refused the new account. If the file fails after a
    successful keychain write, restore its original keychain value.
    """
    old_keychain = _read_keychain_auth() if _is_default_auth(auth_path) else None
    if old_keychain is not None:
        compact = json.dumps(
            {k: v for k, v in auth.items() if k != _CLAIMS_KEY}, separators=(",", ":")
        )
        if not _write_keychain_auth(compact):
            return False
    try:
        _write_vendor_auth(auth_path, auth)
    except OSError:
        if old_keychain is not None and not _write_keychain_auth(old_keychain):
            log_red("❌ Could not restore Codex keychain after a file write failure.")
        raise
    return True


def _read_claims(auth_path: Path) -> dict | None:
    """Non-secret account claims of a profile or auth file. None if missing/unreadable.

    Current cached claims need no credential-store access. Older caches are
    rebuilt once from the saved login, and remain usable when the store is offline."""
    meta = profile_secrets.load_metadata(auth_path)
    if meta is None:
        return None
    stored = meta.get(_CLAIMS_KEY)
    if profile_secrets.SECRETS_KEY in meta and (
        not isinstance(stored, dict) or stored.get("_revision") != _CLAIMS_REVISION
    ):
        auth = _load_profile(auth_path)
        if auth is not None:
            return _claims_from_auth(auth)
    if isinstance(stored, dict) and profile_secrets.SECRETS_KEY in meta:
        return {**stored, "expires_str": _format_unix_time(stored.get("expires_epoch"))}
    if profile_secrets.SECRETS_KEY in meta:
        return None
    try:
        return _claims_from_auth(meta)
    except Exception:
        return None


def _token_key_from_auth(auth: dict) -> str | None:
    """The identity-bearing secret, in ``_SECRET_FIELDS`` order (as the fingerprint)."""
    tokens = auth.get("tokens") or {}
    if not isinstance(tokens, dict):
        tokens = {}
    for key in ("refresh_token", "access_token", "id_token"):
        if isinstance(tokens.get(key), str) and tokens[key]:
            return tokens[key]
    for key in ("OPENAI_API_KEY", "access_token"):
        if isinstance(auth.get(key), str) and auth[key]:
            return auth[key]
    return None


def _token_key_from_text(text: str | None) -> str | None:
    """Fingerprint of the identity token in a raw auth-JSON string."""
    auth = _parse_auth(text)
    key = _token_key_from_auth(auth) if auth is not None else None
    return profile_secrets.fingerprint(key) if key else None


def _token_key_from_path(path: Path) -> str | None:
    """Fingerprint of the identity token in *path* — from the ``_secrets``
    marker when its tokens are in the store, so this never reads the store."""
    meta = profile_secrets.load_metadata(path)
    if meta is None:
        return None
    marker = meta.get(profile_secrets.SECRETS_KEY)
    if isinstance(marker, dict):
        return marker.get("fingerprint") or None
    key = _token_key_from_auth(meta)
    return profile_secrets.fingerprint(key) if key else None


def _credential_aliases(profile: Path) -> list[Path]:
    token = _token_key_from_path(profile)
    identity = _identity_key(_read_claims(profile))
    if profile.parent != _account_dir() or token is None or identity is None:
        return [profile]
    return [
        candidate
        for candidate in sorted(_account_dir().glob("*.json"))
        if _token_key_from_path(candidate) == token
        and _identity_key(_read_claims(candidate)) == identity
    ]


def _active_profile(active_text: str | None = None) -> Path | None:
    text = active_text if active_text is not None else _read_active_auth_text()
    if text is None:
        return None
    active_token = _token_key_from_text(text)
    active_identity = _identity_key(_claims_from_text(text))
    marked = _marked_profile()
    marked_identity = _identity_key(_read_claims(marked)) if marked else None
    if (
        marked is not None
        and active_token is not None
        and (active_identity is None or marked_identity in (None, active_identity))
        and _token_key_from_path(marked) == active_token
    ):
        return marked

    token_matches = []
    identity_matches = []
    for profile in _account_dir().glob("*.json"):
        identity = _identity_key(_read_claims(profile))
        if active_identity is not None and identity == active_identity:
            identity_matches.append(profile)
        if active_identity is not None and identity not in (None, active_identity):
            continue
        if active_token is not None and _token_key_from_path(profile) == active_token:
            token_matches.append(profile)
    if len(token_matches) == 1:
        return token_matches[0]
    if marked in identity_matches and not token_matches:
        return marked
    return identity_matches[0] if len(identity_matches) == 1 and not token_matches else None


def _read_codex_auth_text() -> str | None:
    secret = _read_keychain_auth()
    if secret:
        try:
            json.loads(secret)
            return secret
        except ValueError:
            pass
    auth_path = _auth_file()
    if not auth_path.is_file():
        return None
    try:
        return auth_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _read_active_claims() -> dict | None:
    text = _read_codex_auth_text()
    return _claims_from_text(text) if text else None


def _parse_last_refresh(text: str) -> float | None:
    """Epoch seconds of an auth JSON's last_refresh stamp; None if absent/bad.
    codex rewrites this stamp on every login and token refresh, so it orders
    the keychain item and auth.json by true freshness."""
    try:
        value = json.loads(text)["last_refresh"]
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _read_active_auth_text() -> str | None:
    """Raw active-auth JSON text — the NEWEST of the keychain item and
    auth.json, ordered by last_refresh. Neither source is trustworthy alone:
    codex rotates tokens keychain-only during normal use (auth.json goes
    stale), but `codex login` writes auth.json without touching the keychain
    item (keychain goes stale — a blind keychain-first read here overwrote
    fresh logins with pre-login tokens, observed live). Ties and unstamped
    sources prefer the keychain, codex's primary read source."""
    secret = _read_keychain_auth()
    if secret:
        try:
            json.loads(secret)
        except ValueError:
            secret = None
    file_text = None
    auth_path = _auth_file()
    if auth_path.is_file():
        try:
            file_text = auth_path.read_text(encoding="utf-8")
        except OSError:
            file_text = None
    if secret and file_text:
        file_ts = _parse_last_refresh(file_text)
        keychain_ts = _parse_last_refresh(secret)
        if file_ts is not None and (keychain_ts is None or file_ts > keychain_ts):
            return file_text
        return secret
    return secret or file_text


def _copy_active_auth_to(dest: Path) -> None:
    """Save the active codex auth as profile dest (and its exact-token aliases).
    No-op when the active auth is missing or not JSON. Refuses to write when
    dest already holds a DIFFERENT account — fold-back/sync callers only ever
    sync the same account, and a cross-account write destroys dest's only
    token copy (observed live when a stale keychain diverged from auth.json)."""
    text = _read_active_auth_text()
    auth = _parse_auth(text)
    if auth is None:
        return
    if dest.is_file():
        dest_key = _identity_key(_read_claims(dest))
        text_key = _identity_key(_claims_from_text(text))
        if dest_key is None or text_key is None:
            token = _token_key_from_auth(auth)
            if token is None or token != _token_key_from_path(dest):
                return
        elif dest_key != text_key:
            log_yellow(
                f"⚠️  Not syncing active auth into {dest.name}: it belongs to a different account."
            )
            return
    for alias in _credential_aliases(dest):
        _save_profile(alias, auth)


def _identity_label(claims: dict | None) -> str:
    if not claims:
        return "(unreadable)"
    email, name = claims.get("email"), claims.get("name")
    if name and email:
        return f"{name} <{email}>"
    return email or name or "(unknown)"


def _identity_key(claims: dict | None) -> tuple[str, str] | None:
    """Key used to decide whether a saved profile matches the live auth file."""
    if not claims:
        return None
    account = claims.get("account_id")
    email = claims.get("email")
    if not isinstance(account, str) or not account or not isinstance(email, str) or not email:
        return None
    return account, email.casefold()


def _expiry_status(claims: dict | None) -> tuple[str, str]:
    """(display text, color) — color carries meaning but text never relies on it alone."""
    if not claims or not claims.get("expires_str"):
        return "—", DIM
    now = datetime.now().timestamp()
    exp = claims["expires_epoch"]
    if exp <= now:
        return f"{claims['expires_str']} (EXPIRED)", RED
    if exp - now < 24 * 3600:
        return f"{claims['expires_str']} (soon)", YELLOW
    return claims["expires_str"], GREEN


def _list_expiry_status(claims: dict | None) -> tuple[str, str]:
    return expiry_status((claims or {}).get("expires_epoch"))


def _token_expired_or_soon(claims: dict | None) -> bool:
    """True when the access_token is expired or within 24h of expiry. Unknown
    expiry returns False — we won't force a network call on a token we can't
    judge (and revocation, unlike expiry, isn't visible in the claims anyway)."""
    if not claims or not claims.get("expires_epoch"):
        return False
    return claims["expires_epoch"] - datetime.now().timestamp() < 24 * 3600


# ── OAuth token refresh (mirrors codex-rs login/src/auth/manager.rs) ────────

# Verified against openai/codex codex-rs/login/src/auth/manager.rs:
# REFRESH_TOKEN_URL + public CLIENT_ID; refresh requests carry no scope.
_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


def _http_error_message(code: int, _body: str) -> str:
    """Codex's classifier for the shared refresh helper: any 4xx is the token
    endpoint rejecting the refresh_token itself (revoked — see
    _is_revoked_error), 5xx is transient. The response body is not consulted."""
    return f"HTTP {code} from token endpoint (refresh token may be expired or revoked)"


def _oauth_refresh(refresh_token: str) -> tuple[dict | None, str | None]:
    """Exchange a refresh_token for fresh tokens. Returns (response, None) on
    success, (None, error message) on failure — never raises, never logs tokens."""
    return oauth_token_refresh(
        _OAUTH_TOKEN_URL,
        {
            "client_id": _OAUTH_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        http_error=_http_error_message,
    )


def _refresh_token_of(auth: dict | None) -> str | None:
    if not isinstance(auth, dict):
        return None
    tokens = auth.get("tokens") or {}
    return tokens.get("refresh_token") or auth.get("refresh_token")


def _read_refresh_token(path: Path) -> str | None:
    try:
        auth = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return _refresh_token_of(auth)


def _with_refreshed_tokens(auth: dict, refreshed: dict) -> dict:
    """Merge refreshed token fields into *auth* (in place) and stamp last_refresh."""
    tokens = auth.setdefault("tokens", {})
    for key in ("id_token", "access_token", "refresh_token"):
        if refreshed.get(key):
            tokens[key] = refreshed[key]
    # Same shape codex writes (chrono Utc::now() → RFC3339 with Z suffix).
    auth["last_refresh"] = (
        datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )
    return auth


def _apply_refreshed_tokens(path: Path, refreshed: dict) -> None:
    """Write refreshed token fields into codex's auth.json in place."""
    auth = json.loads(path.read_text(encoding="utf-8"))
    _write_vendor_auth(path, _with_refreshed_tokens(auth, refreshed))
    # Keep codex's keychain in lock-step when we just rewrote the active auth
    # (no-op for profile files and off-macOS).
    _mirror_active_auth_to_keychain(path)


def _is_revoked_error(error: str | None) -> bool:
    """True when the token endpoint outright rejected the refresh_token (HTTP
    4xx) — a genuine revocation, as opposed to a transient network/server
    hiccup (URLError, HTTP 5xx, timeout)."""
    return (error or "").startswith("HTTP 4")


def _refresh_file(
    path: Path, label: str, relogin_hint: str | None = None, *, active_text: str | None = None
) -> tuple[dict | None, str | None]:
    """Refresh the tokens stored in one auth-format file.

    Returns (response, None) on success. On failure returns (None, kind):
    kind is "revoked" when the refresh_token is missing or was rejected
    outright (HTTP 4xx) — only a fresh login helps — or "transient" for a
    network/server hiccup (URLError, HTTP 5xx, timeout) — safe to retry later.
    relogin_hint overrides the default per-profile guidance (the active auth
    isn't a profile name, so `login-switch {label}` would be nonsensical there).
    """
    hint = relogin_hint or f"Re-login with: codex-accounts login-switch {label}"
    is_profile = active_text is None
    auth = _load_profile(path) if is_profile else _parse_auth(active_text)
    refresh_token = _refresh_token_of(auth)
    if is_profile and auth is None and profile_secrets.SECRETS_KEY in (profile_secrets.load_metadata(path) or {}):
        # Tokens should be in the store but it did not answer (locked keychain,
        # no secret-tool session): retry later, not a dead refresh token.
        log_red(f"❌ Could not read the saved tokens of {label} from the credential store")
        log_yellow("   Unlock the credential store and retry.")
        return None, "transient"
    if not refresh_token:
        log_red(f"❌ No refresh_token found in {label}")
        log_yellow(f"   {hint}")
        return None, "revoked"
    refreshed, error = _oauth_refresh(refresh_token)
    if refreshed is None:
        if _is_revoked_error(error):
            log_red(f"❌ Refresh token revoked/dead for {label}: {error}")
            log_yellow(f"   {hint}")
            return None, "revoked"
        log_red(f"❌ Refresh failed for {label}: {error}")
        log_yellow("   Token endpoint unreachable — retry later.")
        return None, "transient"
    if not is_profile:
        if _read_active_auth_text() != active_text:
            log_yellow("⚠️  Codex changed its login during refresh; retry.")
            return None, "transient"
        if not _activate_profile_auth(path, _with_refreshed_tokens(auth, refreshed)):
            log_red("❌ Could not update the active Codex keychain.")
            return None, "transient"
        return refreshed, None
    aliases = _credential_aliases(path)
    _with_refreshed_tokens(auth, refreshed)
    for alias in aliases:
        _save_profile(alias, auth)
    return refreshed, None


def _sync_refreshed_profile(profile_path: Path) -> bool:
    if _active_profile() != profile_path:
        return False
    auth = _load_profile(profile_path)  # memoised: the refresh just stored it
    if auth is None:
        return False
    auth_path = _auth_file()
    _write_vendor_auth(auth_path, auth)
    _mirror_active_auth_to_keychain(auth_path)
    _set_current_profile(profile_path)
    return True


def _recover_switched_auth(auth_path: Path, profile_file: Path, name: str) -> int:
    """Bring a just-restored but expired token back to life without a browser:
    OAuth-refresh in place and mirror the rotated result into the profile so it
    stays live. Fallback ladder for the cases refresh can't fix:

    - refresh_token revoked/invalid (auth rejection, HTTP 4xx) or absent → only
      a fresh login helps, so escalate to `login-switch` (interactive browser
      flow; Codex-scoped, does not affect the ChatGPT web session).
    - network / server hiccup (URLError, HTTP 5xx) → non-fatal: leave the tokens
      in place and let codex self-refresh on next use. A transient blip must not
      trigger a disruptive re-login.

    Returns the process exit code to propagate from `switch`."""
    refresh_token = _read_refresh_token(auth_path)
    if refresh_token:
        refreshed, error = _oauth_refresh(refresh_token)
        if refreshed is not None:
            _apply_refreshed_tokens(auth_path, refreshed)
            _copy_active_auth_to(profile_file)
            print(f"{DIM}   (token was expired — refreshed in place){RESET}")
            return 0
        # Only a genuine auth rejection (4xx) means the refresh_token is dead;
        # network errors and 5xx are transient and must not pop a browser.
        if not _is_revoked_error(error):
            log_yellow(f"⚠️  Could not refresh after switch ({error}); codex will retry on next use.")
            return 0

    log_yellow(f"⚠️  Saved token for '{name}' is revoked — re-logging in via browser…")
    return cmd_login_switch(name)


# ── terminal rendering ───────────────────────────────────────────────────

def _claims_lines(claims: dict | None) -> list[str]:
    if claims is None:
        return [f"{YELLOW}No auth file found.{RESET} Run: {BOLD}codex login{RESET}"]

    has_any = any(
        claims.get(k)
        for k in ("email", "name", "plan", "account_id", "organization_id", "issuer", "expires_str")
    )
    if not has_any:
        return [f"{YELLOW}No readable account claims found.{RESET}"]

    lines = [f"{BOLD}Account{RESET}       : {_identity_label(claims)}"]
    if claims.get("plan"):
        lines.append(f"{DIM}Plan{RESET}          : {_plan_cell(claims)}")
    if claims.get("account_id"):
        lines.append(f"{DIM}Account ID{RESET}    : {claims['account_id']}")
    if claims.get("organization_id"):
        lines.append(f"{DIM}Organization{RESET}  : {claims['organization_id']}")
    if claims.get("issuer"):
        lines.append(f"{DIM}Issuer{RESET}        : {claims['issuer']}")
    expires_text, color = _expiry_status(claims)
    lines.append(f"{DIM}Expires{RESET}       : {color}{expires_text}{RESET}")
    return lines


def _short_id(value: str | None) -> str:
    if not value:
        return f"{DIM}—{RESET}"
    if len(value) <= 14:
        return value
    return f"{value[:8]}…{value[-4:]}"


def _plan_cell(claims: dict | None) -> str:
    """Display the Codex plan name consistently in tables, pickers and panels."""
    plan = (claims or {}).get("plan")
    if not isinstance(plan, str) or not plan:
        return f"{DIM}—{RESET}"
    code = plan.lower()
    text = _PLAN_LABELS.get(code) or usage_format.capitalize_first(plan) or plan
    if code == "free":
        return text
    return f"{plan_tier_color(text, _PLAN_TIERS)}{text}{RESET}"


def _usage_cell(window: usage_format.UsageWindow | None, window_kind: str) -> str:
    if window is None:
        return f"{DIM}—{RESET}"
    percent = f"{usage_color(window.percentage)}{window.percentage}%{RESET}"
    return usage_format.format_usage_window(window, window_kind, percent)


# Codex shows every column unconditionally except the reset-voucher pair (hidden
# while no row knows its count); the usage columns are right-aligned before
# measuring. The shared renderer owns the borders/widths/padding.
_TABLE_COLUMNS = [
    ("PROFILE", "profile"),
    ("ACCOUNT", "account"),
    ("PLAN", "plan"),
    ("ID", "account_id"),
    ("5H USED", "usage_5h"),
    ("1W USED", "usage_1week"),
    *RESET_COLUMNS,
    ("UPDATED", "usage_updated"),
    ("AUTH", "expires"),
    ("STATE", "status"),
]


def _period_label(minutes: int | None) -> str:
    if minutes is None:
        return "period unknown"
    for unit, size in (("w", 10080), ("d", 1440), ("h", 60)):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


def _print_accounts_table(rows: list[dict], columns=_TABLE_COLUMNS) -> None:
    accounts_table(
        rows,
        columns,
        optional_columns=RESET_OPTIONAL_COLUMNS,
        align_keys=("usage_5h", "usage_1week"),
        numeric_keys=("resets",),
    )


# ── commands ─────────────────────────────────────────────────────────────

def cmd_who() -> int:
    status_lines: list[str]
    if have("codex"):
        result = subprocess.run(["codex", "login", "status"], capture_output=True, text=True)
        text = (result.stdout or result.stderr or "").strip()
        status_lines = text.splitlines() if text else [f"{DIM}(no output){RESET}"]
    else:
        status_lines = [f"{RED}codex command not found{RESET}  {DIM}(install: npm install -g @openai/codex){RESET}"]
    panel("Codex Login Status", status_lines)

    print()
    panel("Current Auth Claims", _claims_lines(_read_active_claims()))
    return 0


def _save_profile_auth(name: str, auth_text: str, *, login_switch: bool = False) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1
    auth = _parse_auth(auth_text)
    if auth is None:
        log_red(f"❌ Codex auth is not valid JSON: {_auth_file()}")
        return 1

    # A normal save may have read stale auth.json while Codex rotated the keychain.
    # An explicit login-switch always selects the credential returned by login.
    publish = True
    if not login_switch:
        keychain_text = _read_keychain_auth()
        keychain_ts = _parse_last_refresh(keychain_text) if keychain_text else None
        auth_ts = _parse_last_refresh(auth_text)
        if keychain_ts is not None and (auth_ts is None or keychain_ts > auth_ts):
            latest = json.loads(keychain_text)
            if _identity_key(_claims_from_auth(latest)) != _identity_key(_claims_from_auth(auth)):
                log_yellow("⚠️  The active Codex account changed during save; retry.")
                return 1
            auth = latest
            publish = False

    identity = _identity_key(_claims_from_auth(auth))
    aliases = [profile_file]
    if identity is not None and identity == _identity_key(_read_claims(profile_file)):
        aliases = _credential_aliases(profile_file)
    try:
        if publish and not _activate_profile_auth(_auth_file(), auth):
            log_red("❌ Could not activate the Codex login in the keychain.")
            return 1
        for alias in aliases:
            _save_profile(alias, auth)
        _set_current_profile(profile_file)
    except OSError as exc:
        log_red(f"❌ Could not save Codex profile: {exc}")
        return 1

    if login_switch and _restart_codex_daemon() is False:
        return 1

    success_panel(
        "Saved Codex profile",
        name,
        _claims_lines(_read_claims(profile_file)),
        title=f"Profile: {name}",
        details=(f"→ {profile_file}",),
    )
    return 0


def cmd_save(name: str | None = None) -> int:
    auth_text = _read_active_auth_text()
    if auth_text is None:
        log_red(f"❌ No Codex auth file found: {_auth_file()}")
        log_yellow("   Run: codex login")
        return 1
    if name is None:
        claims = _claims_from_text(auth_text) or {}
        email = claims.get("email")
        if not isinstance(email, str) or not email:
            log_red(
                "❌ Could not derive a name from the active account (no email found) "
                "-- pass a name explicitly."
            )
            return 1
        name = email_local_part(email)
        profile = _profile_file(name)
        if profile is None:
            return 1
        identity = _identity_key(claims)
        if profile.exists() and (identity is None or _identity_key(_read_claims(profile)) != identity):
            log_red(f"❌ Profile '{name}' already exists for a different or unknown identity.")
            log_yellow("   Choose a separate profile with: codex-accounts save <name>")
            return 1
    return _save_profile_auth(name, auth_text)


def cmd_list(*, fetch_usage: bool = True, only_active: bool = False, json_output: bool = False) -> int:
    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    if not profiles:
        if usage_format.json_empty_list(json_output):
            return 0
        log_yellow("⚠️  No saved Codex profiles.")
        print(f"{DIM}   Add one with: codex-accounts save <profile_name>{RESET}", file=sys.stderr)
        return 0

    active_text = _read_active_auth_text()
    active_profile = _active_profile(active_text)
    active_claims = _claims_from_text(active_text) if active_text else None
    profile_claims = [
        (p, active_claims if p == active_profile and active_claims is not None else _read_claims(p))
        for p in profiles
    ]
    if only_active:
        if active_profile is None:
            if usage_format.json_empty_list(json_output):
                return 0
            usage_format.print_no_active_account("Codex", "codex-accounts")
            return 0
        # Filter before fetching so only the active account's usage is queried.
        profile_claims = [(p, c) for p, c in profile_claims if p == active_profile]

    empty_usage = usage_format.UsageSnapshot(
        hourly=None,
        weekly=None,
        refreshed_at=None,
        error=None,
    )
    def _fetch(item: tuple[Path, object]) -> usage_format.UsageSnapshot:
        # Independent per account: read the token (one store read per saved
        # profile), GET the usage endpoint. Never writes auth.json, so these run
        # concurrently; the only write is a legacy profile's one-time migration
        # of its OWN file.
        profile_path, _claims = item
        auth = _parse_auth(active_text) if profile_path == active_profile else _load_profile(profile_path)
        usage = usage_format.fetch_usage(auth)
        if usage.error and usage.error.startswith(("HTTP 401", "HTTP 403")):
            return empty_usage
        # One extra GET when vouchers exist. The autoswitch probe never reaches this;
        # quota_reset does (via `list --json`) but sets SKIP_RESET_EXPIRY_ENV to opt out.
        return usage_format.with_reset_expiries(usage, auth)

    if fetch_usage:
        spinner = Spinner("Fetching Codex usage…")
        with spinner:
            usages = fetch_parallel(
                profile_claims,
                _fetch,
                spinner,
                "Fetching Codex usage…",
                labels=[p.stem for p, _ in profile_claims],
            )
    else:
        usages = [empty_usage] * len(profile_claims)

    last = usage_cache.with_last_readings(
        "codex", [(p, _identity_key(c), usage) for (p, c), usage in zip(profile_claims, usages)]
    )
    # --json stays live-only: quota_reset compares its readings to detect a reset.
    usages = usages if json_output else last

    # The usage response reflects subscription changes made since token issuance.
    profile_claims = [
        (path, {**(claims or {}), "plan": usage.plan} if usage.plan else claims)
        for (path, claims), usage in zip(profile_claims, usages)
    ]

    if json_output:
        entries = [
            {
                "name": profile_path.stem,
                "active": profile_path == active_profile,
                "usage": {
                    "hourly": usage_format.usage_window_to_json(usage.hourly),
                    "weekly": usage_format.usage_window_to_json(usage.weekly),
                    "refreshed_at": usage.refreshed_at,
                    "error": usage.error,
                },
                "no_quota_api": False,
                "reset_vouchers": usage_format.reset_vouchers_json(usage.reset_vouchers),
                # Raw plan code, no ANSI (_plan_cell's colored form is for the
                # table). Quota-reset detection compares it across ticks to
                # tell a plan upgrade's rescaled percentage from a reset.
                "plan": claims.get("plan") if claims else None,
            }
            for (profile_path, claims), usage in zip(profile_claims, usages)
        ]
        print(json.dumps(entries))
        return 0

    states = usage_format.state_cells([(p, _identity_key(c)) for p, c in profile_claims], {active_profile})
    rows = []
    for (profile_path, claims), usage, status in zip(profile_claims, usages, states):
        name = profile_path.stem
        is_active = profile_path == active_profile
        expires_text, color = _list_expiry_status(claims)
        rows.append(
            {
                "profile": f"{GREEN}{BOLD}{name}{RESET}" if is_active else name,
                "account": _identity_label(claims) if claims else f"{RED}(unreadable){RESET}",
                "plan": _plan_cell(claims),
                "account_id": _short_id((claims or {}).get("account_id")),
                "usage_5h": _usage_cell(usage.hourly, "5h"),
                "usage_1week": _usage_cell(usage.weekly, "1week"),
                **reset_voucher_cells(usage.reset_vouchers),
                "usage_updated": usage_format.format_refreshed_at(usage),
                "expires": f"{color}{expires_text}{RESET}",
                "status": status,
            }
        )

    if only_active:
        print(f"{BOLD}Current Codex account{RESET}")
    else:
        print(f"{BOLD}Saved Codex profiles{RESET}  {DIM}({len(rows)}){RESET}")
    period_headers = {}
    for slot, key, minutes, title in (
        ("hourly", "usage_5h", 300, "SHORT USED"),
        ("weekly", "usage_1week", 10080, "LONG USED"),
    ):
        windows = [getattr(usage, slot) for usage in usages]
        if any(w and w.window_minutes not in (None, minutes) for w in windows):
            period_headers[key] = title
            for row, window in zip(rows, windows):
                if window:
                    row[key] += f" ({_period_label(window.window_minutes)})"
    columns = [(period_headers.get(key, title), key) for title, key in _TABLE_COLUMNS]
    _print_accounts_table(rows, columns)
    return 0


def _restart_codex_daemon(*, standalone_hint: bool = True) -> bool | None:
    """Reload the shared daemon, or return None for standalone Codex."""
    # Old Codex and standalone sessions have no shared daemon to reload.
    socket = _codex_home() / "app-server-control" / "app-server-control.sock"
    if not socket.exists():
        if standalone_hint:
            print(f"{DIM}   Restart existing standalone Codex sessions to use this account.{RESET}")
        return None
    if not _is_default_auth(_auth_file()):
        log_red("❌ CODEX_AUTH_JSON must point to CODEX_HOME/auth.json for the Codex daemon.")
        return False
    command = ["codex", "app-server", "daemon"]
    # Codex can wait 375s for its lifecycle lock, then spend up to 300s
    # draining the old server before launching and probing its replacement.
    for action, expected, timeout in (("version", "running", 10), ("restart", "restarted", 780)):
        if action == "restart":
            print(f"{DIM}   Restarting the shared Codex daemon to load this account…{RESET}", flush=True)
        try:
            result = subprocess.run(
                command + [action], capture_output=True, encoding="utf-8", timeout=timeout
            )
            if result.returncode:
                detail = f"exit code {result.returncode}"
            else:
                response = json.loads(result.stdout)
                if isinstance(response, dict) and response.get("status") == expected:
                    continue
                detail = f"response did not confirm status '{expected}'"
        except subprocess.TimeoutExpired:
            detail = f"timed out after {timeout}s"
        except OSError:
            detail = "could not run Codex"
        except ValueError:
            detail = "invalid response"
        log_red(
            f"❌ Credentials were saved, but the Codex daemon could not reload them "
            f"(daemon {action}: {detail}). Run: codex app-server daemon restart"
        )
        return False
    return True


def cmd_switch(name: str, *, restart_daemon: bool = True) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        print()
        cmd_list()
        return 1

    auth_path = _auth_file()
    original_active = _read_active_auth_text()
    if original_active is not None:
        # Preserve the latest CLI-rotated outgoing token before restoring a
        # different profile. Never silently strand the previous account.
        outgoing_profile = _active_profile(original_active)
        if outgoing_profile is not None:
            _copy_active_auth_to(outgoing_profile)

    # Load after fold-back so switching to the same profile uses live tokens.
    auth = _load_profile(profile_file)
    if auth is None:
        log_red(f"❌ Saved tokens for '{name}' are unreadable or missing from the credential store.")
        log_yellow(f"   Re-login with: codex-accounts login-switch {name}")
        return 1

    # A parked account may have an expired access token. Refresh the saved
    # target before modifying either active credential store.
    if _token_expired_or_soon(_read_claims(profile_file)):
        token = _refresh_token_of(auth)
        if not token:
            log_yellow(f"⚠️  Switch cancelled: '{name}' has no refresh token.")
            log_yellow(f"   Re-login with: codex-accounts login-switch {name}")
            return 1
        refreshed, error = _oauth_refresh(token)
        if refreshed is None:
            log_yellow(f"⚠️  Switch cancelled ({error}); the current login was preserved.")
            if _is_revoked_error(error):
                log_yellow(f"   Re-login with: codex-accounts login-switch {name}")
            return 1
        auth = _with_refreshed_tokens(auth, refreshed)
        _save_profile(profile_file, auth)

    # A running Codex process may have refreshed the original token while the
    # network request ran. Do not write a stale account over its new generation.
    if _read_active_auth_text() != original_active:
        log_yellow("⚠️  Codex changed its login during switch; retry.")
        return 1

    backup_label = None
    if auth_path.is_file():
        in_store = profile_secrets.backup("codex", auth_path.read_text(encoding="utf-8"))
        backup_label = profile_secrets.status()[0] if in_store else str(_backup_dir() / "latest")

    try:
        if not _activate_profile_auth(auth_path, auth):
            log_red("❌ Codex keychain could not be updated; original login was preserved.")
            return 1
        _set_current_profile(profile_file)
    except OSError as exc:
        log_red(f"❌ Could not switch Codex account: {exc}")
        return 1

    if restart_daemon and _restart_codex_daemon() is False:
        return 1

    ok("Switched Codex profile to", name)
    if backup_label:
        print(f"{DIM}   (previous auth backed up to {backup_label}){RESET}")

    print()
    return cmd_who()


def _pick(rows: list[tuple[Path, dict | None]], action: Callable[[str], int], verb: str) -> int:
    """Shared switch/remove picker: both commands render the same rows."""
    return choose_and_run(
        "a Codex",
        [(profile.stem, _identity_label(claims), _plan_cell(claims)) for profile, claims in rows],
        action,
        cancel_message=f"{verb.capitalize()} cancelled.",
        active=p.stem if (p := _active_profile()) else None,
    )


def cmd_switch_interactive() -> int:
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    now = datetime.now().timestamp()
    valid_profiles = []
    for profile in profiles:
        claims = _read_claims(profile)
        expires_epoch = claims.get("expires_epoch") if claims else None
        if expires_epoch is not None and expires_epoch > now:
            valid_profiles.append((profile, claims))

    if not valid_profiles:
        log_yellow("⚠️  No unexpired Codex profiles available to switch.")
        return 1
    return _pick(valid_profiles, cmd_switch, "switch")


# ── auto-switch wiring ───────────────────────────────────────────────────────
# Supplies the shared autoswitch.run_autoswitch engine with codex-specific data
# only: which profiles exist, which is active, how to check one's usage without
# activating it, and how to actually switch. The engine owns every decision
# (threshold, candidate selection, notifications) — see autoswitch.py.

def _autoswitch_probe(name: str, auth: dict | None = None) -> usage_format.UsageWindow | None:
    """Read the active login's quota or load a candidate's saved credentials.

    Probing never activates a candidate. A missing profile or failed probe
    leaves its usage unknown.
    """
    if auth is None:
        profile_file = _profile_file(name)
        if profile_file is None or not profile_file.is_file():
            return None
        auth = _load_profile(profile_file)
        if auth is None:
            return None
    snapshot = usage_format.fetch_usage(auth)
    if snapshot.error:
        return None
    return autoswitch.pick_window(snapshot.hourly, snapshot.weekly)


def _autoswitch_switch(name: str) -> bool:
    """Activate *name* before the engine attempts the post-switch reload."""
    return cmd_switch(name, restart_daemon=False) == 0


def _autoswitch_resume() -> bool:
    """Start a NEW codex session continuing the last conversation.

    A "restart" here is only ever an addition: `codex resume --last`
    (docs/autoswitch-hot-reload-spike.md, codex section) opens a fresh process
    that picks up where the old one left off. No running process is signalled,
    terminated or otherwise touched. Only reached on the auto-restart rung,
    which autoswitch.build_restart grants an interactive run alone.
    """
    if not have("codex"):
        log_yellow("⚠️  codex is not on PATH — cannot resume the session automatically.")
        return False
    return subprocess.run(["codex", "resume", "--last"]).returncode == 0


def _render_autoswitch(outcome: autoswitch.SwitchOutcome) -> None:
    if outcome.reason == "disabled":
        log_yellow("⚠️  Auto-switch is disabled (see ~/.ai-accounts/config.json: enabled).")
    elif outcome.reason == "no_active":
        log_yellow("⚠️  No active Codex profile — nothing to auto-switch from.")
    elif outcome.reason == "unknown":
        log_yellow(f"⚠️  Could not determine usage for {outcome.from_profile}.")
    elif outcome.reason == "below_threshold":
        print(f"{outcome.from_profile} is at {outcome.used_pct}% used — below the switch threshold.")
    elif outcome.reason == "no_candidate":
        log_yellow(
            f"⚠️  {outcome.from_profile} is at {outcome.used_pct}% used and no other "
            "Codex account is available to switch to."
        )
    elif outcome.reason == "switch_failed":
        log_red(f"❌ {outcome.error}")
    else:  # "switched"
        ok("Auto-switched Codex account", f"{outcome.from_profile} → {outcome.to_profile}")
        if outcome.restarted is not True:
            # The switch already happened; a restart that never ran (unattended
            # poll) or failed must not undo that — hand the session back to the
            # user instead of reporting a failure.
            log_yellow(
                autoswitch.manual_restart_message(
                    "codex", outcome.from_profile or "?", outcome.to_profile or "?"
                )
            )


def cmd_autoswitch() -> int:
    account_dir = _account_dir()
    profiles = [p.stem for p in sorted(account_dir.glob("*.json"))] if account_dir.is_dir() else []
    active_text = _read_active_auth_text()
    active_profile = _active_profile(active_text) if active_text is not None else None
    active = active_profile.stem if active_profile is not None else None
    active_auth = _parse_auth(active_text)

    def probe(name: str) -> usage_format.UsageWindow | None:
        # Codex can rotate the live token before the saved profile is updated.
        return _autoswitch_probe(name, active_auth if name == active else None)

    def restart() -> bool:
        reloaded = _restart_codex_daemon(standalone_hint=False)
        if reloaded is not None:
            return reloaded
        resume = autoswitch.build_restart(
            "codex", _autoswitch_resume, interactive=sys.stdout.isatty()
        )
        return resume() if resume is not None else False

    outcome = autoswitch.run_autoswitch(
        "codex",
        profiles,
        active,
        probe,
        _autoswitch_switch,
        restart,
    )
    _render_autoswitch(outcome)
    return 1 if outcome.reason == "switch_failed" else 0


def cmd_remove(name: str) -> int:
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        return 1
    was_current = _marked_profile() == profile_file
    profile_secrets.delete(profile_file, "codex")
    if was_current:
        _current_profile_marker().unlink(missing_ok=True)
    ok("Removed Codex profile", name, bold=False)
    return 0


def cmd_remove_interactive() -> int:
    profiles = sorted(_account_dir().glob("*.json")) if _account_dir().is_dir() else []
    if not profiles:
        log_yellow("⚠️  No saved Codex profiles.")
        return 1
    return _pick([(profile, _read_claims(profile)) for profile in profiles], cmd_remove, "remove")


def _refresh_one_profile(name: str, *, show_summary: bool = True) -> tuple[int, str | None]:
    """Refresh one saved profile. Returns (exit_code, failure_kind) — kind is
    None on success, else "revoked" or "transient" (see _refresh_file)."""
    profile_file = _profile_file(name)
    if profile_file is None:
        return 1, None
    if not profile_file.is_file():
        log_red(f"❌ Profile not found: {name}")
        print()
        cmd_list()
        return 1, None

    # Codex rotates the active login's refresh_token in auth.json without
    # touching the saved copy. Refreshing from that spent copy returns
    # refresh_token_reused and OpenAI revokes the live token with it — so fold
    # the live auth back first, the same way `switch` does.
    if _active_profile() == profile_file:
        _copy_active_auth_to(profile_file)

    refreshed, kind = _refresh_file(profile_file, name)
    if refreshed is None:
        return 1, kind

    synced_active = _sync_refreshed_profile(profile_file)
    if show_summary:
        details = []
        if synced_active:
            details.append("(same account is active — auth.json updated too)")
        success_panel(
            "Refreshed Codex profile",
            name,
            _claims_lines(_read_claims(profile_file)),
            title=f"Profile: {name}",
            details=details,
        )
    return 0, None


def _refresh_all_profiles() -> int:
    account_dir = _account_dir()
    profiles = sorted(account_dir.glob("*.json")) if account_dir.is_dir() else []
    if not profiles:
        log_yellow("⚠️  No saved Codex profiles to refresh.")
        return 0

    revoked = []
    transient = []
    profile_tokens = [(profile_path, _token_key_from_path(profile_path)) for profile_path in profiles]
    refreshed_tokens: set[str] = set()
    for profile_path, token in profile_tokens:
        if token is not None and token in refreshed_tokens:
            continue
        if token is not None:
            refreshed_tokens.add(token)
        rc, kind = _refresh_one_profile(profile_path.stem)
        if rc != 0:
            (revoked if kind == "revoked" else transient).append(profile_path.stem)

    cmd_list()
    if revoked:
        log_red(f"❌ Revoked (re-login required): {', '.join(revoked)}")
    if transient:
        log_yellow(f"⚠️  Transient failure, retry later: {', '.join(transient)}")
    if revoked or transient:
        return 1
    ok(f"All {len(profiles)} profile(s) refreshed.")
    return 0


def _refresh_active_auth() -> int:
    auth_path = _auth_file()
    active_text = _read_active_auth_text()
    if active_text is None:
        log_red(f"❌ No Codex auth file found: {auth_path}")
        log_yellow("   Run: codex login")
        return 1

    profile_path = _active_profile(active_text)
    refreshed, _kind = _refresh_file(
        auth_path, "the active auth", relogin_hint="Re-login with: codex login", active_text=active_text
    )
    if refreshed is None:
        return 1
    if profile_path is not None:
        _copy_active_auth_to(profile_path)
        _set_current_profile(profile_path)
        details = (f"(synced back to profile: {profile_path.stem})",)
    else:
        log_yellow("⚠️  No unambiguous current profile — run: codex-accounts switch <name>")
        details = ()

    success_panel(
        "Refreshed active Codex auth.",
        None,
        _claims_lines(_read_claims(auth_path)),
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
    auth_path = _auth_file()
    active_text = _read_active_auth_text()
    if active_text is None:
        log_red(f"❌ No Codex auth file found: {auth_path}")
        log_yellow("   Run: codex login")
        return 1

    profile_path = _active_profile(active_text)
    if profile_path is None:
        log_red("❌ No unambiguous current profile.")
        log_yellow("   Select it first with: codex-accounts switch <name>")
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


@contextmanager
def _suppress_interrupt_echo():
    try:
        import termios

        fd = sys.stdin.fileno()
        if not os.isatty(fd) or not hasattr(termios, "ECHOCTL"):
            yield
            return
        original = termios.tcgetattr(fd)
        if not original[3] & termios.ECHOCTL:
            yield
            return
        quiet = original.copy()
        quiet[3] &= ~termios.ECHOCTL
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
    except (ImportError, OSError):
        yield
        return

    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, original)


def _run_isolated_login() -> tuple[str | None, int]:
    with tempfile.TemporaryDirectory(prefix="codex-accounts-login-") as temp_dir:
        login_home = Path(temp_dir)
        env = os.environ.copy()
        env["CODEX_HOME"] = str(login_home)
        env.pop("CODEX_ACCOUNT_DIR", None)
        env.pop("CODEX_AUTH_JSON", None)
        try:
            with _suppress_interrupt_echo():
                login = subprocess.run(
                    ["codex", "login", "-c", 'cli_auth_credentials_store="file"'],
                    env=env,
                )
        except KeyboardInterrupt:
            log_yellow("Login cancelled. Your current profile was not changed.")
            return None, 130
        if login.returncode != 0:
            log_red("❌ codex login did not complete successfully")
            return None, login.returncode
        try:
            return (login_home / "auth.json").read_text(encoding="utf-8"), 0
        except OSError as error:
            log_red(f"❌ codex login completed without a readable auth.json: {error}")
            return None, 1


def cmd_login_switch(name: str) -> int:
    if not ensure_tool("codex"):
        return 1
    if _profile_file(name) is None:
        return 1
    auth_text, returncode = _run_isolated_login()
    if auth_text is None:
        return returncode
    # The current session can rotate its tokens while the browser login is open.
    outgoing_profile = _active_profile(_read_active_auth_text())
    if outgoing_profile is not None:
        _copy_active_auth_to(outgoing_profile)
    return _save_profile_auth(name, auth_text, login_switch=True)


# ── entry point ───────────────────────────────────────────────────────────

@quiet_keyboard_interrupt
def main(argv: list[str] | None = None) -> int:
    argv = normalize_command_argv(list(sys.argv[1:] if argv is None else argv))
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(format_help(i18n.t("help.codex", default=HELP)))
        return 0

    command, *rest = argv

    if command == "config":
        return cm.cmd_config(rest, prog="codex-accounts")
    if command in ("who", "current"):
        return cmd_who()
    if command == "save":
        return cmd_save(rest[0] if rest else None)
    if command == "list":
        return cmd_list(json_output="--json" in rest)
    if command == "usage":
        return cmd_list(only_active=True, json_output="--json" in rest)
    if command == "switch":
        if not rest:
            return cmd_switch_interactive()
        return cmd_switch(rest[0])
    if command == "autoswitch":
        return cmd_autoswitch()
    if command == "remove":
        if not rest:
            return cmd_remove_interactive()
        return cmd_remove(rest[0])
    if command == "refresh":
        return cmd_refresh(rest[0] if rest else None)
    if command == "sync":
        return cmd_sync()
    if command == "login-switch":
        if not rest:
            log_red("Usage: codex-accounts login-switch <profile_name>")
            return 1
        return cmd_login_switch(rest[0])

    log_unknown_command(command)
    print(format_help(i18n.t("help.codex", default=HELP)))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
