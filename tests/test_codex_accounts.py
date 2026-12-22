"""Tests for codex-accounts refresh/sync token-update commands.

All filesystem access is redirected into a temp dir via CODEX_HOME; the OAuth
refresh HTTP call is mocked — no network, no real tokens. Run with:
``python -m unittest discover tests``.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from ai_accounts import autoswitch_timer, profile_secrets, quota_reset, usage_format
from ai_accounts import codex_accounts as ca
from ai_accounts.providers import PROVIDERS


def _jwt(payload: dict) -> str:
    def b64(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none'})}.{b64(payload)}.sig"


def _auth_payload(
    account_id: str,
    email: str,
    *,
    refresh_token: str = "rt-old",
    expires_in: int = 10 * 24 * 3600,
    last_refresh: str = "2026-01-01T00:00:00.000000Z",
    plan: str | None = None,
) -> dict:
    exp = int(time.time()) + expires_in
    jwt_claims: dict = {"email": email, "exp": exp, "account_id": account_id}
    if plan:
        # Real tokens namespace the plan under the auth claim URL.
        jwt_claims["https://api.openai.com/auth"] = {"chatgpt_plan_type": plan}
    token = _jwt(jwt_claims)
    return {
        "tokens": {
            "id_token": token,
            "access_token": token,
            "refresh_token": refresh_token,
            "account_id": account_id,
        },
        "last_refresh": last_refresh,
    }


_PROBED = {"acct-a": "alpha", "acct-b": "beta", "acct-g": "gamma"}


def _probed(auth) -> str:
    """Which test profile an auth dict handed to fetch_usage belongs to."""
    account = auth["tokens"]["account_id"]
    return _PROBED.get(account, account.removeprefix("acct-"))


class _TtyStringIO(io.StringIO):
    """A capture buffer that reports itself as a terminal.

    ``cmd_autoswitch`` reads ``sys.stdout.isatty()`` to decide whether there is
    a session to restart into; a plain StringIO is correctly seen as unattended.
    """

    def isatty(self) -> bool:
        return True


class _CodexHomeMixin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.home),
                "CODEX_ACCOUNT_DIR": str(self.home / "accounts"),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CODEX_AUTH_JSON", None)
        (self.home / "accounts").mkdir(parents=True)

        # Keychain isolation: codex mirrors the active auth into the REAL
        # "Codex Auth" service, keyed by a hash of CODEX_HOME. With CODEX_HOME
        # pointed at a fresh temp dir, an unmocked mirror writes a new junk item
        # into the developer's login keychain on every run. Capture the write
        # instead of executing it; reads default to "no item" (tests that need a
        # keychain-backed login patch _read_keychain_auth themselves).
        self.keychain_writes: list[str] = []
        write = mock.patch.object(
            ca, "_write_keychain_auth",
            side_effect=lambda content: (self.keychain_writes.append(content), True)[1],
        )
        write.start()
        self.addCleanup(write.stop)
        read = mock.patch.object(ca, "_read_keychain_auth", return_value=None)
        read.start()
        self.addCleanup(read.stop)

    @pytest.fixture(autouse=True)
    def _use_profile_store(self, profile_store):
        # The dict-backed fake credential store from conftest.py.
        self.store = profile_store

    def stored(self, key: str):
        """Decoded value the fake store holds under *key* (single chunk)."""
        parsed = profile_secrets._parse_head(self.store.slots[key])
        assert parsed is not None and parsed[0] == 1, "expected a single-chunk value"
        return json.loads(parsed[2])

    def saved(self, path: Path) -> dict:
        """A profile as persisted: its file's metadata merged with the tokens
        the fake store holds for it (a plaintext profile is returned as-is)."""
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop(ca._CLAIMS_KEY, None)
        marker = data.pop(profile_secrets.SECRETS_KEY, None)
        if marker:
            for field, value in self.stored(marker["key"]).items():
                *parents, leaf = field.split(".")
                node = data
                for part in parents:
                    node = node.setdefault(part, {})
                node[leaf] = value
        return data

    def write_auth(self, payload: dict) -> Path:
        path = self.home / "auth.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def write_profile(self, name: str, payload: dict) -> Path:
        path = self.home / "accounts" / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def mark_current(self, name: str) -> Path:
        path = self.home / "accounts" / ".current-profile"
        path.write_text(name, encoding="utf-8")
        return path

    def run_quiet(self, fn, *args) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return fn(*args)

    def run_capture(self, fn, *args) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(*args)
        return rc, out.getvalue(), err.getvalue()


class SafeSwitchRegressionTests(_CodexHomeMixin):
    def test_expired_target_refresh_failure_preserves_current_login(self):
        old = _auth_payload("acct-old", "old@example.test")
        self.write_auth(old)
        self.write_profile("next", _auth_payload("acct-next", "next@example.test", expires_in=-3600))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "network timeout")):
            self.assertEqual(self.run_quiet(lambda: ca.cmd_switch("next", restart_daemon=False)), 1)
        self.assertEqual(json.loads((self.home / "auth.json").read_text())["tokens"]["account_id"], "acct-old")

    def test_expired_target_refreshes_before_live_credentials_change(self):
        old = _auth_payload("acct-old", "old@example.test")
        self.write_auth(old)
        profile = self.write_profile("next", _auth_payload("acct-next", "next@example.test", expires_in=-3600))
        observed = []
        def renew(token):
            observed.append(token)
            self.assertEqual(json.loads((self.home / "auth.json").read_text())["tokens"]["account_id"], "acct-old")
            return {"access_token": _jwt({"exp": int(time.time()) + 864000}), "refresh_token": "rt-new"}, None
        with mock.patch.object(ca, "_oauth_refresh", side_effect=renew):
            self.assertEqual(self.run_quiet(lambda: ca.cmd_switch("next", restart_daemon=False)), 0)
        self.assertEqual(observed, ["rt-old"])
        self.assertEqual(json.loads((self.home / "auth.json").read_text())["tokens"]["refresh_token"], "rt-new")
        self.assertEqual(self.saved(profile)["tokens"]["refresh_token"], "rt-new")

    def test_keychain_failure_does_not_replace_auth_file(self):
        old = _auth_payload("acct-old", "old@example.test")
        self.write_auth(old)
        self.write_profile("next", _auth_payload("acct-next", "next@example.test"))
        with (
            mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(old)),
            mock.patch.object(ca, "_write_keychain_auth", return_value=False),
        ):
            self.assertEqual(self.run_quiet(lambda: ca.cmd_switch("next", restart_daemon=False)), 1)
        self.assertEqual(json.loads((self.home / "auth.json").read_text())["tokens"]["account_id"], "acct-old")


class OauthRefreshRequestTests(unittest.TestCase):
    """_oauth_refresh must send the exact request codex-rs sends."""

    def test_request_shape_and_success(self):
        captured = {}

        class FakeResponse:
            def read(self):
                return json.dumps({"access_token": "at-new"}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode())
            captured["content_type"] = request.get_header("Content-type")
            return FakeResponse()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            refreshed, error = ca._oauth_refresh("rt-123")

        self.assertIsNone(error)
        self.assertEqual(refreshed, {"access_token": "at-new"})
        self.assertEqual(captured["url"], "https://auth.openai.com/oauth/token")
        self.assertEqual(captured["content_type"], "application/json")
        self.assertEqual(
            captured["body"],
            {
                "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                "grant_type": "refresh_token",
                "refresh_token": "rt-123",
            },
        )

    def test_http_error_is_reported_not_raised(self):
        import urllib.error

        err = urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b""))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            refreshed, error = ca._oauth_refresh("rt-bad")
        self.assertIsNone(refreshed)
        self.assertIn("401", error)


class ReadActiveAuthTextTests(_CodexHomeMixin):
    """_read_active_auth_text feeds every persist path with the NEWEST of the
    keychain item and auth.json (compared by last_refresh). Neither source is
    trustworthy alone: codex rotates tokens keychain-only during normal use
    (stale auth.json), but `codex login` writes auth.json without touching
    the keychain item (stale keychain — a blind keychain-first read clobbered
    fresh logins with pre-login tokens, observed live)."""

    def test_prefers_valid_keychain_json_over_auth_json_file(self):
        # Equal last_refresh stamps (fixture default) — tie goes to the keychain.
        self.write_auth(_auth_payload("acct-file", "file@x.com"))
        kc_secret = json.dumps(_auth_payload("acct-kc", "kc@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=kc_secret):
            text = ca._read_active_auth_text()
        self.assertEqual(text, kc_secret)

    def test_prefers_fresher_auth_json_over_stale_keychain(self):
        # The login-switch regression: `codex login` just wrote fresh tokens to
        # auth.json; the keychain still holds the pre-login mirror. The fresh
        # file must win or the login is silently destroyed.
        auth = self.write_auth(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-fresh-login",
                last_refresh="2026-07-11T12:00:00.000000Z",
            )
        )
        stale_kc = json.dumps(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-pre-login",
                last_refresh="2026-07-11T11:19:07.000000Z",
            )
        )
        with mock.patch.object(ca, "_read_keychain_auth", return_value=stale_kc):
            text = ca._read_active_auth_text()
        self.assertEqual(text, auth.read_text())

    def test_prefers_fresher_keychain_over_stale_auth_json(self):
        self.write_auth(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-stale",
                last_refresh="2026-07-11T11:00:00.000000Z",
            )
        )
        fresh_kc = json.dumps(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-rotated",
                last_refresh="2026-07-11T12:00:00.000000Z",
            )
        )
        with mock.patch.object(ca, "_read_keychain_auth", return_value=fresh_kc):
            text = ca._read_active_auth_text()
        self.assertEqual(text, fresh_kc)

    def test_unstamped_auth_json_loses_to_stamped_keychain(self):
        payload = _auth_payload("acct-w", "w@x.com", refresh_token="rt-unstamped")
        del payload["last_refresh"]
        self.write_auth(payload)
        kc = json.dumps(_auth_payload("acct-w", "w@x.com", refresh_token="rt-kc"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=kc):
            text = ca._read_active_auth_text()
        self.assertEqual(text, kc)

    def test_falls_back_to_auth_json_when_keychain_absent(self):
        auth = self.write_auth(_auth_payload("acct-file", "file@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            text = ca._read_active_auth_text()
        self.assertEqual(text, auth.read_text())

    def test_falls_back_to_auth_json_when_keychain_content_is_invalid_json(self):
        auth = self.write_auth(_auth_payload("acct-file", "file@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value="not json"):
            text = ca._read_active_auth_text()
        self.assertEqual(text, auth.read_text())

    def test_returns_none_when_nothing_available(self):
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            self.assertIsNone(ca._read_active_auth_text())


class SaveCommandTests(_CodexHomeMixin):
    """cmd_save must persist the *active* auth keychain-first — codex may
    rotate tokens (e.g. a fresh browser login) into the keychain only,
    leaving auth.json stale. Saving auth.json bytes would silently discard
    that rotation into the profile."""

    def test_save_persists_keychain_content_over_stale_auth_json(self):
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-stale"))
        live = json.dumps(_auth_payload("acct-w", "w@x.com", refresh_token="rt-live"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=live):
            rc = self.run_quiet(ca.cmd_save, "work")

        self.assertEqual(rc, 0)
        saved = self.saved(self.home / "accounts" / "work.json")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-live")
        # auth.json rewritten from the same content so file and keychain agree
        auth = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(auth["tokens"]["refresh_token"], "rt-live")

    def test_save_never_pushes_stale_auth_json_over_a_newer_keychain(self):
        # codex rotates keychain-only, so auth.json goes stale. A keychain read
        # that misses once makes save fall back to it; converging the live
        # stores must not then write that spent token into the keychain.
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-stale"))
        live = json.dumps(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-live",
                last_refresh="2026-07-11T12:00:00.000000Z",
            )
        )
        reads = iter([None])
        with mock.patch.object(ca, "_keychain_account", return_value="tester"), \
                mock.patch.object(ca, "_read_keychain_auth", side_effect=lambda: next(reads, live)):
            self.assertEqual(self.run_quiet(ca.cmd_save, "work"), 0)
        self.assertEqual(self.keychain_writes, [])

    def test_save_works_with_keychain_only_login_no_auth_json_file(self):
        # Pure keychain-backed login: codex never wrote auth.json at all.
        live = json.dumps(_auth_payload("acct-k", "k@x.com", refresh_token="rt-kc"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=live):
            rc = self.run_quiet(ca.cmd_save, "kc-only")

        self.assertEqual(rc, 0)
        saved = self.saved(self.home / "accounts" / "kc-only.json")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-kc")

    def test_save_without_auth_or_keychain_errors(self):
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_save, "nope")
        self.assertEqual(rc, 1)
        self.assertFalse((self.home / "accounts" / "nope.json").exists())

    def test_save_without_name_derives_name_from_active_email(self):
        # Given: no name passed, active auth carries an email claim.
        self.write_auth(_auth_payload("acct-u", "user@example.com"))

        # When: save is called with no name.
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_save)

        # Then: the profile is created named after the email's local part.
        self.assertEqual(rc, 0)
        saved = self.home / "accounts" / "user.json"
        self.assertTrue(saved.is_file())

    def test_save_without_name_preserves_other_workspace_for_same_email(self):
        personal = _auth_payload("personal-id", "user@example.com", plan="plus")
        business = _auth_payload("business-id", "user@example.com", plan="team")
        existing = self.write_profile("user", personal)
        self.write_auth(business)
        marker = self.mark_current("user")
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc, _, err = self.run_capture(ca.cmd_save)
            self.assertEqual(rc, 1)
            self.assertIn("codex-accounts save <name>", err)
            self.assertEqual(marker.read_text(), "user")
            self.assertEqual(self.saved(existing), personal)
            self.assertEqual(self.run_quiet(ca.cmd_save, "business"), 0)
        self.assertEqual(self.saved(existing), personal)
        self.assertEqual(self.saved(existing.with_name("business.json")), business)

    def test_save_without_name_errors_when_no_email_found(self):
        # Given: active auth whose token carries no email/preferred_username/upn claim.
        token = _jwt({"account_id": "acct-u", "exp": int(time.time()) + 3600})
        self.write_auth(
            {
                "tokens": {
                    "id_token": token,
                    "access_token": token,
                    "refresh_token": "rt-u",
                    "account_id": "acct-u",
                },
                "last_refresh": "2026-01-01T00:00:00.000000Z",
            }
        )

        # When: save is called with no name.
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc, _out, err = self.run_capture(ca.cmd_save)

        # Then: a clear error is shown and no profile file is created.
        self.assertEqual(rc, 1)
        self.assertIn("Could not derive a name", err)
        self.assertEqual(list((self.home / "accounts").glob("*.json")), [])

    def test_login_switch_saves_isolated_auth(self):
        fresh = json.dumps(_auth_payload("acct-new", "new@x.com", refresh_token="rt-fresh"))
        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_run_isolated_login", return_value=(fresh, 0)):
            rc = self.run_quiet(ca.cmd_login_switch, "newacct")

        self.assertEqual(rc, 0)
        saved = self.saved(self.home / "accounts" / "newacct.json")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-fresh")

    def test_login_switch_to_business_preserves_personal_alias_and_reloads_daemon(self):
        personal = _auth_payload("personal", "me@example.com", plan="plus",
                                 last_refresh="2026-07-01T00:00:00Z")
        business = _auth_payload("business", "me@example.com", plan="team", refresh_token="rt-biz")
        self.write_auth(personal)
        alias = self.write_profile("personal", personal)
        self.write_profile("selected", personal)
        self.mark_current("personal")
        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(personal)), \
                mock.patch.object(ca, "_run_isolated_login", return_value=(json.dumps(business), 0)), \
                mock.patch.object(ca, "_restart_codex_daemon", return_value=True) as restart:
            self.assertEqual(self.run_quiet(ca.cmd_login_switch, "selected"), 0)
        self.assertEqual(self.saved(alias), personal)
        self.assertEqual(json.loads((self.home / "auth.json").read_text()), business)
        self.assertEqual(json.loads(self.keychain_writes[-1]), business)
        restart.assert_called_once_with()

    def test_login_switch_keychain_failure_preserves_target_and_active_login(self):
        personal = _auth_payload("personal", "me@example.com", plan="free")
        business = _auth_payload("business", "me@example.com", plan="team")
        auth_file = self.write_auth(personal)
        target = self.write_profile("selected", personal)
        self.mark_current("selected")
        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(personal)), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=False), \
                mock.patch.object(ca, "_run_isolated_login", return_value=(json.dumps(business), 0)):
            self.assertEqual(self.run_quiet(ca.cmd_login_switch, "selected"), 1)
        self.assertEqual(self.saved(target), personal)
        self.assertEqual(json.loads(auth_file.read_text()), personal)

    def test_login_switch_cancellation_is_quiet_and_preserves_profiles(self):
        current = self.write_profile(
            "current", _auth_payload("acct-old", "old@x.com", refresh_token="rt-current")
        )
        self.write_auth(_auth_payload("acct-old", "old@x.com", refresh_token="rt-current"))
        self.mark_current("current")

        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca.subprocess, "run", side_effect=KeyboardInterrupt):
            rc, _out, err = self.run_capture(ca.cmd_login_switch, "newacct")

        self.assertEqual(rc, 130)
        self.assertIn("Login cancelled", err)
        self.assertEqual(self.saved(current)["tokens"]["refresh_token"], "rt-current")
        self.assertFalse((self.home / "accounts" / "newacct.json").exists())

    def test_login_switch_restores_control_character_echo_after_cancellation(self):
        terminal = mock.Mock()
        terminal.fileno.return_value = 5
        termios = mock.Mock(ECHOCTL=0x40, TCSANOW=0)
        original = [0, 0, 0, 0x40, 0, 0, []]
        termios.tcgetattr.return_value = original

        with mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca.sys, "stdin", terminal), \
                mock.patch.object(ca.os, "isatty", return_value=True), \
                mock.patch.dict(sys.modules, {"termios": termios}), \
                mock.patch.object(ca.subprocess, "run", side_effect=KeyboardInterrupt):
            rc = self.run_quiet(ca._run_isolated_login)

        self.assertEqual(rc, (None, 130))
        self.assertEqual(
            termios.tcsetattr.call_args_list,
            [mock.call(5, 0, [0, 0, 0, 0, 0, 0, []]), mock.call(5, 0, original)],
        )

    @mock.patch.object(ca.platform, "system", new=lambda: "Darwin")
    def test_login_switch_fresh_file_login_beats_stale_keychain_and_updates_it(self):
        # The observed live disaster: `codex login` wrote the fresh login to
        # auth.json ONLY; the keychain still held the previous account's
        # (already-revoked) mirror. Save must persist the fresh login — not
        # resurrect the stale mirror — and converge the keychain to match.
        self.write_auth(
            _auth_payload(
                "acct-new", "new@x.com", refresh_token="rt-fresh-login",
                last_refresh="2026-07-11T12:00:00.000000Z",
            )
        )
        stale_kc = json.dumps(
            _auth_payload(
                "acct-old", "old@x.com", refresh_token="rt-dead",
                last_refresh="2026-07-11T11:19:07.000000Z",
            )
        )
        written = []
        with mock.patch.object(ca, "_read_keychain_auth", return_value=stale_kc), \
                mock.patch.object(ca, "_write_keychain_auth", side_effect=lambda c: written.append(c) or True):
            rc = self.run_quiet(ca.cmd_save, "newacct")

        self.assertEqual(rc, 0)
        saved = self.saved(self.home / "accounts" / "newacct.json")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-fresh-login")
        auth = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(auth["tokens"]["refresh_token"], "rt-fresh-login")
        # keychain mirror converged to the fresh login too
        self.assertTrue(written, "cmd_save must update the stale keychain mirror")
        self.assertEqual(json.loads(written[-1])["tokens"]["refresh_token"], "rt-fresh-login")

    def test_login_switch_uses_isolated_login_without_logging_out_current_profile(self):
        current = self.write_profile(
            "current", _auth_payload("acct-old", "old@x.com", refresh_token="rt-current")
        )
        self.write_auth(_auth_payload("acct-old", "old@x.com", refresh_token="rt-current"))
        self.mark_current("current")
        fresh = _auth_payload("acct-new", "new@x.com", refresh_token="rt-new")
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if command[:2] == ["codex", "login"]:
                login_home = Path(kwargs.get("env", {}).get("CODEX_HOME", self.home))
                login_home.mkdir(parents=True, exist_ok=True)
                (login_home / "auth.json").write_text(json.dumps(fresh), encoding="utf-8")
            return mock.Mock(returncode=0)

        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca.subprocess, "run", side_effect=fake_run):
            rc = self.run_quiet(ca.cmd_login_switch, "newacct")

        self.assertEqual(rc, 0)
        self.assertNotIn(["codex", "logout"], [command for command, _kwargs in calls])
        login_call = next((item for item in calls if item[0][:2] == ["codex", "login"]), None)
        self.assertIsNotNone(login_call)
        self.assertNotEqual(Path(login_call[1]["env"]["CODEX_HOME"]), self.home)
        self.assertIn('cli_auth_credentials_store="file"', login_call[0])
        self.assertEqual(self.saved(current)["tokens"]["refresh_token"], "rt-current")
        saved = self.saved(self.home / "accounts" / "newacct.json")
        self.assertEqual(saved["tokens"]["refresh_token"], "rt-new")

    def test_login_switch_updates_exact_token_aliases(self):
        shared = _auth_payload("acct-a", "a@x.com", refresh_token="rt-shared")
        self.write_profile("primary", shared)
        alias = self.write_profile("alias", shared)
        self.write_auth(_auth_payload("acct-current", "current@x.com"))
        fresh = json.dumps(_auth_payload("acct-a", "a@x.com", refresh_token="rt-fresh"))

        with mock.patch.object(ca, "ensure_tool", return_value=True), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca, "_run_isolated_login", return_value=(fresh, 0)):
            rc = self.run_quiet(ca.cmd_login_switch, "primary")

        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(alias)["tokens"]["refresh_token"], "rt-fresh")

    def test_save_keeps_other_same_account_profile_independent(self):
        # Given: a fresh login and another named profile for the same account.
        alias = self.write_profile(
            "alias", _auth_payload("acct-a", "a@x.com", refresh_token="rt-stale")
        )
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-live"))

        # When: the fresh login is saved as the current profile.
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_save, "primary")

        # Then: only the named profile is written and the sibling stays intact.
        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(alias)["tokens"]["refresh_token"], "rt-stale")
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(), "primary")


class CopyActiveAuthGuardTests(_CodexHomeMixin):
    """_copy_active_auth_to serves fold-back/sync callers that only ever sync
    the SAME account; writing a different account's tokens into dest destroys
    dest's only copy (observed live when a stale keychain diverged from
    auth.json). The guard refuses cross-account writes."""

    def test_refuses_to_overwrite_profile_of_different_account(self):
        dest = self.home / "accounts" / "other.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(_auth_payload("acct-other", "other@x.com", refresh_token="rt-other")))
        self.write_auth(_auth_payload("acct-active", "active@x.com", refresh_token="rt-active"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            self.run_quiet(ca._copy_active_auth_to, dest)
        kept = self.saved(dest)
        self.assertEqual(kept["tokens"]["refresh_token"], "rt-other")

    def test_still_syncs_same_account(self):
        dest = self.home / "accounts" / "mine.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(_auth_payload("acct-a", "a@x.com", refresh_token="rt-old")))
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-rotated"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            self.run_quiet(ca._copy_active_auth_to, dest)
        synced = self.saved(dest)
        self.assertEqual(synced["tokens"]["refresh_token"], "rt-rotated")


class RefreshCommandTests(_CodexHomeMixin):
    def test_refresh_profile_writes_new_tokens_and_last_refresh(self):
        profile = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}),
               "id_token": "idt-new", "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            rc = self.run_quiet(ca.cmd_refresh, "work")

        self.assertEqual(rc, 0)
        data = self.saved(profile)
        self.assertEqual(data["tokens"]["access_token"], new["access_token"])
        self.assertEqual(data["tokens"]["id_token"], "idt-new")
        self.assertEqual(data["tokens"]["refresh_token"], "rt-new")
        self.assertNotEqual(data["last_refresh"], "2026-01-01T00:00:00.000000Z")
        if os.name == "posix":
            self.assertEqual(profile.stat().st_mode & 0o777, 0o600)

    def test_refresh_profile_keeps_same_account_profile_independent(self):
        # Given: two named profiles for one account with independent token chains.
        self.write_profile("primary", _auth_payload("acct-a", "a@x.com", refresh_token="rt-primary"))
        alias = self.write_profile(
            "alias", _auth_payload("acct-a", "a@x.com", refresh_token="rt-alias")
        )
        new = {
            "access_token": _jwt({"exp": int(time.time()) + 864000}),
            "refresh_token": "rt-new",
        }

        # When: one profile refreshes successfully.
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            rc = self.run_quiet(ca.cmd_refresh, "primary")

        # Then: the sibling retains its own refresh token.
        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(alias)["tokens"]["refresh_token"], "rt-alias")

    def test_refresh_active_profile_also_updates_auth_json(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        auth = self.write_auth(_auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}),
               "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            self.run_quiet(ca.cmd_refresh, "work")

        auth_data = json.loads(auth.read_text())
        self.assertEqual(auth_data["tokens"]["refresh_token"], "rt-new")

    def test_refresh_active_profile_uses_the_token_codex_rotated(self):
        # Codex rotated auth.json after the last fold-back; the saved copy is spent.
        # Sending it trips OpenAI's refresh_token_reused and kills the live login.
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-spent"))
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-live"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}),
               "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)) as refresh:
            rc = self.run_quiet(ca.cmd_refresh, "work")

        self.assertEqual(rc, 0)
        refresh.assert_called_once_with("rt-live")

    def test_refresh_other_profile_leaves_auth_json_alone(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        auth = self.write_auth(_auth_payload("acct-p", "p@x.com"))
        before = auth.read_text()
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000})}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            self.run_quiet(ca.cmd_refresh, "work")
        self.assertEqual(auth.read_text(), before)

    def test_refresh_failure_leaves_profile_unchanged(self):
        payload = _auth_payload("acct-w", "w@x.com")
        profile = self.write_profile("work", payload)
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "HTTP 401")):
            rc = self.run_quiet(ca.cmd_refresh, "work")
        self.assertEqual(rc, 1)
        self.assertEqual(self.saved(profile), payload)

    def test_refresh_missing_refresh_token_errors(self):
        payload = _auth_payload("acct-w", "w@x.com")
        del payload["tokens"]["refresh_token"]
        self.write_profile("work", payload)
        rc = self.run_quiet(ca.cmd_refresh, "work")
        self.assertEqual(rc, 1)

    def test_refresh_unknown_profile_errors(self):
        rc = self.run_quiet(ca.cmd_refresh, "nope")
        self.assertEqual(rc, 1)

    def test_refresh_all_continues_past_failures(self):
        self.write_profile("good", _auth_payload("acct-g", "g@x.com", refresh_token="rt-g"))
        self.write_profile("bad", _auth_payload("acct-b", "b@x.com", refresh_token="rt-b"))

        def fake_refresh(token):
            if token == "rt-g":
                return {"access_token": _jwt({"exp": int(time.time()) + 864000})}, None
            return None, "HTTP 401"

        with mock.patch.object(ca, "_oauth_refresh", side_effect=fake_refresh):
            rc, out, _err = self.run_capture(ca.cmd_refresh, "--all")
        self.assertEqual(rc, 1)  # at least one failure
        text = ca._ANSI_RE.sub("", out)
        self.assertIn("Refreshed Codex profile: good", text)
        self.assertIn("Saved Codex profiles", text)

    def test_refresh_all_success(self):
        self.write_profile("a", _auth_payload("acct-a", "a@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000})}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            rc = self.run_quiet(ca.cmd_refresh, "--all")
        self.assertEqual(rc, 0)

    def test_refresh_all_prints_profile_panels_then_final_list_table(self):
        self.write_profile("a", _auth_payload("acct-a", "a@x.com", refresh_token="rt-a"))
        self.write_profile("b", _auth_payload("acct-b", "b@x.com", refresh_token="rt-b"))

        def refresh(token):
            account_id = "acct-a" if token == "rt-a" else "acct-b"
            email = "a-new@x.com" if token == "rt-a" else "b-new@x.com"
            return {
                "access_token": _jwt(
                    {"email": email, "exp": int(time.time()) + 864000, "account_id": account_id}
                ),
                "refresh_token": f"{token}-new",
            }, None

        with mock.patch.object(ca, "_oauth_refresh", side_effect=refresh):
            rc, out, _err = self.run_capture(ca.cmd_refresh, "--all")

        text = ca._ANSI_RE.sub("", out)
        self.assertEqual(rc, 0)
        self.assertTrue(text.startswith("✅ Refreshed Codex profile: a"))
        self.assertEqual(text.count("Saved Codex profiles"), 1)
        self.assertIn("Profile: a", text)
        self.assertIn("Profile: b", text)
        self.assertIn("a-new@x.com", text)
        self.assertIn("b-new@x.com", text)

    def test_refresh_all_refreshes_same_account_profiles_independently(self):
        # Given: two named profiles share an account ID but have separate token chains.
        first = self.write_profile(
            "first", _auth_payload("acct-a", "a@x.com", refresh_token="rt-first")
        )
        second = self.write_profile(
            "second", _auth_payload("acct-a", "a@x.com", refresh_token="rt-second")
        )

        def refresh(token):
            return {
                "access_token": _jwt({"exp": int(time.time()) + 864000}),
                "refresh_token": f"{token}-new",
            }, None

        # When: all profiles are refreshed.
        with mock.patch.object(ca, "_oauth_refresh", side_effect=refresh) as oauth_refresh:
            rc = self.run_quiet(ca.cmd_refresh, "--all")

        # Then: each profile refreshes from and persists its own token chain.
        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0] for call in oauth_refresh.call_args_list],
            ["rt-first", "rt-second"],
        )
        self.assertEqual(self.saved(first)["tokens"]["refresh_token"], "rt-first-new")
        self.assertEqual(self.saved(second)["tokens"]["refresh_token"], "rt-second-new")

    def test_refresh_all_refreshes_exact_token_aliases_once(self):
        shared = _auth_payload("acct-a", "a@x.com", refresh_token="rt-shared")
        first = self.write_profile("first", shared)
        second = self.write_profile("second", shared)
        new = {
            "access_token": _jwt({"exp": int(time.time()) + 864000}),
            "refresh_token": "rt-fresh",
        }

        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)) as oauth_refresh:
            rc = self.run_quiet(ca.cmd_refresh, "--all")

        self.assertEqual(rc, 0)
        oauth_refresh.assert_called_once_with("rt-shared")
        self.assertEqual(self.saved(first)["tokens"]["refresh_token"], "rt-fresh")
        self.assertEqual(self.saved(second)["tokens"]["refresh_token"], "rt-fresh")

    def test_refresh_no_arg_refreshes_auth_and_syncs_profile(self):
        auth = self.write_auth(_auth_payload("acct-w", "w@x.com"))
        profile = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}),
               "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)):
            rc = self.run_quiet(ca.cmd_refresh, None)

        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(auth.read_text())["tokens"]["refresh_token"], "rt-new")
        # profile synced from the freshly refreshed auth.json
        self.assertEqual(self.saved(profile)["tokens"]["refresh_token"], "rt-new")

    def test_refresh_uses_live_business_keychain_over_personal_file(self):
        file = self.write_auth(_auth_payload("personal", "me@x.com", refresh_token="rt-personal"))
        business = _auth_payload("business", "me@x.com", refresh_token="rt-live")
        with mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(business)), \
                mock.patch.object(ca, "_oauth_refresh", return_value=({"refresh_token": "rt-new"}, None)) as oauth:
            self.assertEqual(self.run_quiet(ca.cmd_refresh, None), 0)
        oauth.assert_called_once_with("rt-live")
        self.assertEqual(json.loads(file.read_text())["tokens"]["account_id"], "business")

    def test_refresh_preserves_workspace_switched_during_oauth(self):
        self.write_auth(_auth_payload("personal", "me@x.com"))
        business = _auth_payload("business", "me@x.com", refresh_token="rt-business")

        def switch_while_refreshing(_token):
            self.write_auth(business)
            return {"refresh_token": "rt-personal-new"}, None

        with mock.patch.object(ca, "_oauth_refresh", side_effect=switch_while_refreshing):
            self.assertEqual(self.run_quiet(ca.cmd_refresh, None), 1)
        self.assertEqual(json.loads((self.home / "auth.json").read_text()), business)

    def test_refresh_no_arg_without_auth_errors(self):
        rc = self.run_quiet(ca.cmd_refresh, None)
        self.assertEqual(rc, 1)

    def test_refresh_no_arg_syncback_prefers_genuinely_newer_keychain(self):
        # Sync-back to the matching profile uses the newest active source: if
        # the keychain holds a rotation stamped NEWER than the refresh we just
        # wrote to auth.json (codex rotated concurrently), the keychain wins.
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        profile = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}), "refresh_token": "rt-new"}
        live = json.dumps(
            _auth_payload(
                "acct-w", "w@x.com", refresh_token="rt-keychain-live",
                last_refresh="2030-01-01T00:00:00.000000Z",
            )
        )
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=live), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True):
            rc = self.run_quiet(ca.cmd_refresh, None)

        self.assertEqual(rc, 0)
        self.assertEqual(
            self.saved(profile)["tokens"]["refresh_token"], "rt-keychain-live"
        )

    def test_refresh_http_4xx_classified_as_revoked_with_login_switch_message(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-dead"))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "HTTP 401 from token endpoint")):
            rc, _out, err = self.run_capture(ca.cmd_refresh, "work")
        self.assertEqual(rc, 1)
        self.assertIn("codex-accounts login-switch work", err)

    def test_refresh_active_auth_revoked_suggests_codex_login_not_login_switch(self):
        # "the active auth" is not a profile name — the revoked-token guidance
        # must say `codex login`, not `login-switch the active auth`.
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-dead"))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "HTTP 401 from token endpoint")):
            rc, _out, err = self.run_capture(ca.cmd_refresh, None)
        self.assertEqual(rc, 1)
        self.assertIn("codex login", err)
        self.assertNotIn("login-switch the active auth", err)

    def test_refresh_transient_network_error_gets_distinct_retry_later_message(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-w"))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "network error: timed out")):
            rc, _out, err = self.run_capture(ca.cmd_refresh, "work")
        self.assertEqual(rc, 1)
        self.assertIn("retry later", err.lower())
        self.assertNotIn("login-switch", err)

    def test_refresh_http_5xx_is_transient_not_revoked(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-w"))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "HTTP 503 from token endpoint")):
            rc, _out, err = self.run_capture(ca.cmd_refresh, "work")
        self.assertEqual(rc, 1)
        self.assertIn("retry later", err.lower())
        self.assertNotIn("login-switch", err)

    def test_refresh_all_distinguishes_revoked_from_transient_and_continues(self):
        self.write_profile("dead", _auth_payload("acct-d", "d@x.com", refresh_token="rt-dead"))
        self.write_profile("flaky", _auth_payload("acct-f", "f@x.com", refresh_token="rt-flaky"))
        self.write_profile("good", _auth_payload("acct-g", "g@x.com", refresh_token="rt-good"))

        calls = []

        def fake_refresh(token):
            calls.append(token)
            if token == "rt-dead":
                return None, "HTTP 401 from token endpoint"
            if token == "rt-flaky":
                return None, "network error: timed out"
            return {"access_token": _jwt({"exp": int(time.time()) + 864000})}, None

        with mock.patch.object(ca, "_oauth_refresh", side_effect=fake_refresh):
            rc, _out, err = self.run_capture(ca.cmd_refresh, "--all")

        self.assertEqual(rc, 1)
        # the loop kept going past both failures — every profile was attempted
        self.assertEqual(sorted(calls), ["rt-dead", "rt-flaky", "rt-good"])
        self.assertIn("Revoked (re-login required)", err)
        self.assertIn("codex-accounts login-switch dead", err)
        self.assertIn("Transient failure, retry later", err)
        self.assertIn("flaky", err)


class SyncCommandTests(_CodexHomeMixin):
    def test_sync_copies_auth_to_matching_profile(self):
        auth = self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-live"))
        profile = self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-stale"))
        self.write_profile("other", _auth_payload("acct-o", "o@x.com"))

        rc = self.run_quiet(ca.cmd_sync)
        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(profile), json.loads(auth.read_text()))
        if os.name == "posix":
            self.assertEqual(profile.stat().st_mode & 0o777, 0o600)

    def test_sync_without_matching_profile_errors(self):
        self.write_auth(_auth_payload("acct-x", "x@x.com"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        rc = self.run_quiet(ca.cmd_sync)
        self.assertEqual(rc, 1)

    def test_sync_keychain_only_login(self):
        live = _auth_payload("business", "me@x.com", refresh_token="rt-live")
        profile = self.write_profile("work", _auth_payload("business", "me@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(live)):
            self.assertEqual(self.run_quiet(ca.cmd_sync), 0)
        self.assertEqual(self.saved(profile), live)

    def test_sync_without_auth_file_errors(self):
        rc = self.run_quiet(ca.cmd_sync)
        self.assertEqual(rc, 1)

    def test_sync_prefers_keychain_over_stale_auth_json(self):
        # cmd_sync's whole job is "copy the true active auth to its profile" —
        # it must copy the keychain's live tokens, not a stale auth.json.
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-file-stale"))
        profile = self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-old-profile")
        )
        live = json.dumps(_auth_payload("acct-w", "w@x.com", refresh_token="rt-keychain-live"))

        with mock.patch.object(ca, "_read_keychain_auth", return_value=live):
            rc = self.run_quiet(ca.cmd_sync)

        self.assertEqual(rc, 0)
        self.assertEqual(
            self.saved(profile)["tokens"]["refresh_token"], "rt-keychain-live"
        )

    def test_sync_updates_only_marked_profile_when_account_ids_match(self):
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-live"))
        first = self.write_profile(
            "first", _auth_payload("acct-a", "a@x.com", refresh_token="rt-first")
        )
        second = self.write_profile(
            "second", _auth_payload("acct-a", "a@x.com", refresh_token="rt-second")
        )
        self.mark_current("second")

        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_sync)

        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(first)["tokens"]["refresh_token"], "rt-first")
        self.assertEqual(self.saved(second)["tokens"]["refresh_token"], "rt-live")


class RemoveCommandTests(_CodexHomeMixin):
    def test_remove_current_profile_clears_marker(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        marker = self.mark_current("work")

        rc = self.run_quiet(ca.cmd_remove, "work")

        self.assertEqual(rc, 0)
        self.assertFalse(marker.exists())

    def test_remove_interactive_lists_all_profiles_including_expired(self):
        # Given: one live profile and one expired profile — remove must offer
        # both (unlike switch, expiry is not a reason to hide a profile here).
        self.write_profile("personal", _auth_payload("acct-p", "user@example.com"))
        self.write_profile(
            "old", _auth_payload("acct-o", "old@example.com", expires_in=-3600)
        )

        # When: the user picks the second listed profile (profiles sort
        # alphabetically: "old" then "personal").
        with mock.patch("builtins.input", return_value="2"), mock.patch.object(
            ca, "cmd_remove", return_value=0
        ) as remove:
            rc, out, _err = self.run_capture(ca.cmd_remove_interactive)

        # Then: both profiles are offered and the picked one is removed.
        self.assertEqual(rc, 0)
        self.assertIn("1) old", out)
        self.assertIn("2) personal", out)
        remove.assert_called_once_with("personal")

    def test_remove_interactive_reports_no_saved_profiles(self):
        rc, _out, err = self.run_capture(ca.cmd_remove_interactive)

        self.assertEqual(rc, 1)
        self.assertIn("No saved Codex profiles", err)

    def test_remove_without_name_opens_interactive_selection(self):
        with mock.patch.object(ca, "cmd_remove_interactive", return_value=0) as interactive:
            rc = ca.main(["remove"])

        self.assertEqual(rc, 0)
        interactive.assert_called_once_with()


class ProfileSecretStoreTests(_CodexHomeMixin):
    """Saved profiles keep their tokens in the OS credential store (faked)."""

    _TOKENS = ("rt-placeholder", "at-placeholder")

    def _legacy(self, name: str = "work") -> tuple[Path, dict]:
        payload = _auth_payload("acct-w", "user@example.com", refresh_token="rt-placeholder")
        payload["tokens"]["access_token"] = payload["tokens"]["id_token"] = _jwt(
            {"email": "user@example.com", "exp": int(time.time()) + 10 * 24 * 3600, "tag": "at-placeholder"}
        )
        payload["OPENAI_API_KEY"] = None
        return self.write_profile(name, payload), payload

    def _list(self) -> tuple[int, str, str]:
        empty = usage_format.UsageSnapshot(hourly=None, weekly=None, refreshed_at=None, error=None)
        with mock.patch.object(usage_format, "fetch_usage", return_value=empty):
            return self.run_capture(ca.cmd_list)

    def test_legacy_profile_is_migrated_once_by_list(self):
        profile, payload = self._legacy()

        rc, _out, _err = self._list()

        self.assertEqual(rc, 0)
        text = profile.read_text(encoding="utf-8")
        for token in (*self._TOKENS, payload["tokens"]["access_token"]):
            self.assertNotIn(token, text)
        on_disk = json.loads(text)
        self.assertEqual(on_disk["_secrets"]["key"], "codex--work")
        self.assertTrue(on_disk["_secrets"]["has_refresh_token"])
        self.assertEqual(on_disk["_claims"]["email"], "user@example.com")
        self.assertIsNone(on_disk["OPENAI_API_KEY"])  # null is not a secret
        if os.name == "posix":
            self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.stored("codex--work")["tokens.refresh_token"], "rt-placeholder")
        self.assertEqual(self.saved(profile), payload)

        # A second run is a no-op: nothing left to move.
        _rc, _out, err = self._list()
        self.assertEqual(profile.read_text(encoding="utf-8"), text)
        self.assertNotIn("Moved secrets", err)

    def test_old_claims_cache_repairs_workspace_and_member_once(self):
        profile, payload = self._legacy()
        del payload["tokens"]["account_id"]
        payload["tokens"]["access_token"] = _jwt({"sub": "member", "exp": int(time.time()) + 86400})
        payload["tokens"]["id_token"] = _jwt({"email": "me@example.com", "name": "Member",
                                              "https://api.openai.com/auth": {
                                                  "chatgpt_account_id": "workspace",
                                                  "chatgpt_plan_type": "team"}})
        ca._save_profile(profile, payload)
        meta = json.loads(profile.read_text())
        meta["_claims"] = {"account_id": "member", "expires_epoch": None}
        profile.write_text(json.dumps(meta), encoding="utf-8")
        profile_secrets._cache.clear()
        with mock.patch.object(profile_secrets, "load", return_value=None):
            self.assertEqual(ca._read_claims(profile)["account_id"], "member")
        self.write_auth(payload)
        self.assertEqual(ca._active_profile(), profile)
        with mock.patch.object(profile_secrets, "load", side_effect=AssertionError("store read")):
            claims = ca._read_claims(profile)
        self.assertEqual((claims["account_id"], claims["email"], claims["name"], claims["plan"]),
                         ("workspace", "me@example.com", "Member", "team"))

    def test_metadata_only_commands_never_read_the_store(self):
        profile, payload = self._legacy()
        self.write_auth(payload)
        self._list()  # migrate
        profile_secrets._cache.clear()
        self.store.gets = 0

        rc, out, _err = self.run_capture(lambda: ca.cmd_list(fetch_usage=False))
        with mock.patch.object(ca, "have", return_value=False):
            self.run_capture(ca.cmd_who)

        self.assertEqual(rc, 0)
        self.assertEqual(self.store.gets, 0)
        text = ca._ANSI_RE.sub("", out)
        self.assertIn("user@example.com", text)  # claims come from metadata
        self.assertIn("ACTIVE", text)  # matched via the _secrets fingerprint

    def test_without_a_store_the_legacy_file_is_untouched_with_one_warning(self):
        profile, _payload = self._legacy()
        before = profile.read_bytes()
        self.store.unavailable = True

        rc, _out, err = self._list()

        self.assertEqual(rc, 0)
        self.assertEqual(profile.read_bytes(), before)
        warnings = [line for line in err.splitlines() if "No OS credential store" in line]
        self.assertEqual(len(warnings), 1)

    def test_remove_deletes_the_store_entry(self):
        profile, _payload = self._legacy()
        self._list()  # migrate
        self.assertIn("codex--work", self.store.slots)

        rc = self.run_quiet(ca.cmd_remove, "work")

        self.assertEqual(rc, 0)
        self.assertFalse(profile.exists())
        self.assertNotIn("codex--work", self.store.slots)

    def test_unreadable_store_is_a_transient_refresh_failure_not_revoked(self):
        self._legacy()
        self._list()  # migrate
        profile_secrets._cache.clear()
        self.store.unavailable = True

        with mock.patch.object(ca, "_oauth_refresh") as refresh:
            rc, _out, err = self.run_capture(ca.cmd_refresh, "--all")

        self.assertEqual(rc, 1)
        refresh.assert_not_called()
        self.assertIn("Transient failure, retry later: work", err)
        self.assertNotIn("Revoked", err)

    def test_switch_writes_the_full_vendor_auth_without_our_metadata(self):
        _profile, payload = self._legacy()
        self._list()  # migrate

        # Fail-safes: a fresh token never refreshes, and must never reach the
        # real token endpoint or a browser login.
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_oauth_refresh") as refresh, \
                mock.patch.object(ca, "cmd_login_switch") as relogin:
            rc = self.run_quiet(ca.cmd_switch, "work")

        self.assertEqual(rc, 0)
        refresh.assert_not_called()
        relogin.assert_not_called()
        self.assertEqual(json.loads((self.home / "auth.json").read_text()), payload)

    def test_fetch_usage_accepts_a_loaded_auth_dict(self):
        payload = _auth_payload("acct-w", "user@example.com")
        with mock.patch.object(usage_format, "_request_usage", return_value="network error") as request:
            usage = usage_format.fetch_usage(payload)
        self.assertEqual(usage.error, "network error")
        self.assertEqual(request.call_args.args, (payload["tokens"]["access_token"], "acct-w"))
        self.assertEqual(usage_format.fetch_usage(None).error, "unreadable auth")


class UsageRequestTests(_CodexHomeMixin):
    def test_fetch_usage_sends_codex_headers_and_parses_windows(self):
        auth = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        captured = {}

        class FakeResponse:
            def read(self):
                return json.dumps(
                    {
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 12,
                                "limit_window_seconds": 18_000,
                                "reset_at": 1_800_000_000,
                            },
                            "secondary_window": {
                                "used_percent": 34,
                                "limit_window_seconds": 604_800,
                                "reset_after_seconds": 3600,
                            },
                        }
                    }
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_open(request, timeout=None):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            captured["authorization"] = request.get_header("Authorization")
            captured["accept"] = request.get_header("Accept")
            captured["account"] = request.get_header("Chatgpt-account-id")
            return FakeResponse()

        opener = mock.Mock()
        opener.open.side_effect = fake_open
        with mock.patch("urllib.request.build_opener", return_value=opener):
            usage = usage_format.fetch_usage(auth)

        self.assertEqual(captured["url"], "https://chatgpt.com/backend-api/wham/usage")
        self.assertEqual(captured["timeout"], 20)
        self.assertTrue(captured["authorization"].startswith("Bearer "))
        self.assertEqual(captured["accept"], "application/json")
        self.assertEqual(captured["account"], "acct-w")
        self.assertIsNotNone(usage.hourly)
        self.assertIsNotNone(usage.weekly)
        self.assertEqual(usage.hourly.percentage, 12)
        self.assertEqual(usage.hourly.window_minutes, 300)
        self.assertEqual(usage.hourly.reset_time, 1_800_000_000)
        self.assertEqual(usage.weekly.percentage, 34)
        self.assertEqual(usage.weekly.window_minutes, 10_080)

    def test_snapshot_classifies_weekly_only_primary_window_by_duration(self):
        # Live-account case: the usage API returned only a 7-day window as
        # primary_window with no secondary_window at all. Positional mapping
        # would put it in the 5H slot; duration-based classification must
        # route it to the weekly slot instead.
        payload = {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 58,
                    "limit_window_seconds": 604_800,
                    "reset_after_seconds": 3_600,
                },
            }
        }
        snapshot = usage_format._snapshot(payload)
        self.assertIsNone(snapshot.hourly)
        self.assertIsNotNone(snapshot.weekly)
        self.assertEqual(snapshot.weekly.percentage, 58)
        self.assertEqual(usage_format.format_usage_window(snapshot.hourly, "5h"), "-")
        self.assertRegex(
            usage_format.format_usage_window(snapshot.weekly, "1week"),
            r"^\d+% · \d+d \d+h \d+m$",
        )

    def test_snapshot_keeps_both_long_windows_in_duration_order(self):
        snapshot = usage_format._snapshot({"rate_limit": {
            "primary_window": {"used_percent": 87, "limit_window_seconds": 2592000},
            "secondary_window": {"used_percent": 43, "limit_window_seconds": 604800},
        }})
        self.assertEqual((snapshot.hourly.percentage, snapshot.hourly.window_minutes), (43, 10080))
        self.assertEqual((snapshot.weekly.percentage, snapshot.weekly.window_minutes), (87, 43200))

    def test_snapshot_classifies_hourly_primary_weekly_secondary_by_duration(self):
        # Assumed ordering (primary=hourly, secondary=weekly) still maps
        # correctly when both windows carry a known duration.
        payload = {
            "rate_limit": {
                "primary_window": {"used_percent": 12, "limit_window_seconds": 18_000},
                "secondary_window": {"used_percent": 34, "limit_window_seconds": 604_800},
            }
        }
        snapshot = usage_format._snapshot(payload)
        self.assertEqual(snapshot.hourly.percentage, 12)
        self.assertEqual(snapshot.weekly.percentage, 34)

    def test_snapshot_falls_back_to_position_when_duration_missing(self):
        # limit_window_seconds absent on both windows -- duration can't
        # classify them, so it falls back to the positional assumption.
        payload = {
            "rate_limit": {
                "primary_window": {"used_percent": 12},
                "secondary_window": {"used_percent": 34},
            }
        }
        snapshot = usage_format._snapshot(payload)
        self.assertEqual(snapshot.hourly.percentage, 12)
        self.assertEqual(snapshot.weekly.percentage, 34)

    def test_fetch_usage_reports_error_without_raising(self):
        auth = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        opener = mock.Mock()
        opener.open.side_effect = OSError("offline")
        with mock.patch("urllib.request.build_opener", return_value=opener):
            usage = usage_format.fetch_usage(auth)
        self.assertEqual(usage.error, "network error")

    def test_fetch_usage_does_not_follow_redirects_with_bearer_token(self):
        auth = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        err = urllib.error.HTTPError(
            usage_format.USAGE_URL,
            302,
            "Found",
            {"Location": "https://example.invalid/steal"},
            io.BytesIO(b""),
        )
        opener = mock.Mock()
        opener.open.side_effect = err
        with mock.patch("urllib.request.build_opener", return_value=opener) as build_opener:
            usage = usage_format.fetch_usage(auth)

        self.assertEqual(usage.error, "HTTP 302 from usage endpoint")
        self.assertIs(build_opener.call_args.args[0], usage_format._NoRedirectHandler)

    def test_fetch_usage_treats_window_without_used_percent_as_unknown(self):
        auth = self.write_profile("work", _auth_payload("acct-w", "w@x.com"))

        class FakeResponse:
            def read(self):
                return json.dumps(
                    {"rate_limit": {"primary_window": {"limit_window_seconds": 18_000}}}
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        opener = mock.Mock()
        opener.open.return_value = FakeResponse()
        with mock.patch("urllib.request.build_opener", return_value=opener):
            usage = usage_format.fetch_usage(auth)

        self.assertIsNone(usage.hourly)
        self.assertEqual(usage_format.format_usage_window(usage.hourly, "5h"), "-")

    def test_usage_window_formats_reset_countdown_5h(self):
        window = usage_format.UsageWindow(
            percentage=50,
            reset_time=1_800_000_000,
            window_minutes=300,
        )
        with mock.patch.object(usage_format.time, "time", return_value=1_799_982_480):
            self.assertEqual(usage_format.format_usage_window(window, "5h"), "50% · 4h 52m")

    def test_usage_window_formats_reset_countdown_1week(self):
        window = usage_format.UsageWindow(
            percentage=58,
            reset_time=1_800_000_000,
            window_minutes=10_080,
        )
        with mock.patch.object(usage_format.time, "time", return_value=1_799_902_500):
            self.assertEqual(usage_format.format_usage_window(window, "1week"), "58% · 1d 3h 5m")

    def test_usage_window_shows_zero_units(self):
        window_5h = usage_format.UsageWindow(percentage=0, reset_time=1_800_000_120, window_minutes=300)
        window_1w = usage_format.UsageWindow(percentage=0, reset_time=1_800_003_600, window_minutes=10_080)
        with mock.patch.object(usage_format.time, "time", return_value=1_800_000_000):
            self.assertEqual(usage_format.format_usage_window(window_5h, "5h"), "0% · 0h 2m")
            self.assertEqual(usage_format.format_usage_window(window_1w, "1week"), "0% · 0d 1h 0m")

    def test_usage_cell_matches_required_shape_with_ansi_stripped(self):
        window_5h = usage_format.UsageWindow(percentage=58, reset_time=1_800_000_000, window_minutes=300)
        window_1w = usage_format.UsageWindow(percentage=58, reset_time=1_800_000_000, window_minutes=10_080)
        with mock.patch.object(usage_format.time, "time", return_value=1_799_982_480):
            cell_5h = ca._ANSI_RE.sub("", ca._usage_cell(window_5h, "5h"))
            cell_1w = ca._ANSI_RE.sub("", ca._usage_cell(window_1w, "1week"))
        self.assertRegex(cell_5h, r"^\d+% · \d+h \d+m$")
        self.assertRegex(cell_1w, r"^\d+% · \d+d \d+h \d+m$")

    def test_usage_cell_colors_percent_thresholds(self):
        low = usage_format.UsageWindow(percentage=0, reset_time=None, window_minutes=300)
        mid = usage_format.UsageWindow(percentage=50, reset_time=None, window_minutes=300)
        high = usage_format.UsageWindow(percentage=80, reset_time=None, window_minutes=300)

        self.assertIn(ca.GREEN, ca._usage_cell(low, "5h"))
        self.assertIn(ca.YELLOW, ca._usage_cell(mid, "5h"))
        self.assertIn(ca.RED, ca._usage_cell(high, "5h"))

    def test_usage_table_aligns_weekly_units_to_widest_value(self):
        keys = ("profile", "account", "plan", "account_id", "usage_5h", "resets", "reset_expiry", "usage_updated", "expires", "status")
        rows = [
            dict.fromkeys(keys, "x") | {"usage_1week": f"{ca.YELLOW}58%{ca.RESET} · 2d 13h 8m"},
            dict.fromkeys(keys, "x") | {"usage_1week": f"{ca.GREEN}9%{ca.RESET} · 6d 14h 40m"},
            dict.fromkeys(keys, "x") | {"usage_1week": f"{ca.YELLOW}50%{ca.RESET} · 23d 10h 50m"},
            dict.fromkeys(keys, "x") | {"usage_1week": f"{ca.RED}{ca.BOLD}100%{ca.RESET} · 2d 21h 43m"},
        ]

        out = io.StringIO()
        with redirect_stdout(out):
            ca._print_accounts_table(rows)

        text = ca._ANSI_RE.sub("", out.getvalue())
        self.assertIn("│  58% ·  2d 13h  8m │", text)
        self.assertIn("│   9% ·  6d 14h 40m │", text)
        self.assertIn("│  50% · 23d 10h 50m │", text)
        self.assertIn("│ 100% ·  2d 21h 43m │", text)

    def test_list_includes_usage_columns(self):
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        usage = usage_format.UsageSnapshot(
            hourly=usage_format.UsageWindow(
                percentage=12,
                reset_time=1_800_000_000,
                window_minutes=300,
            ),
            weekly=usage_format.UsageWindow(
                percentage=34,
                reset_time=1_800_003_600,
                window_minutes=10_080,
            ),
            refreshed_at=1_700_000_000,
            error=None,
        )

        out = io.StringIO()
        with mock.patch.object(usage_format, "fetch_usage", return_value=usage) as fetch_usage, \
                mock.patch.object(ca, "_oauth_refresh") as oauth_refresh, \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = ca.cmd_list()

        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("5H USED", text)
        self.assertIn("1W USED", text)
        self.assertIn("UPDATED", text)
        self.assertIn("12%", text)
        self.assertIn("34%", text)
        fetch_usage.assert_called_once()
        oauth_refresh.assert_not_called()

    def test_usage_renders_live_workspace_periods_vouchers_and_time(self):
        now = int(time.time())
        live = _auth_payload("workspace", "me@example.com", plan="team", refresh_token="new")
        live["tokens"].pop("account_id")
        live["tokens"]["access_token"] = _jwt({"email": "me@example.com", "sub": "member"})
        live["tokens"]["id_token"] = _jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "workspace"}})
        self.write_auth(_auth_payload("other", "me@example.com", refresh_token="old"))
        self.write_profile("business", _auth_payload("workspace", "me@example.com"))
        self.mark_current("business")

        def request(url, token, account_id, **kwargs):
            self.assertEqual(account_id, "workspace")
            self.assertEqual(token, live["tokens"]["access_token"])
            if url == usage_format.RESET_CREDITS_URL:
                return {"credits": [{"status": "available", "expires_at":
                         datetime.fromtimestamp(now + 172800, timezone.utc).isoformat()}]}
            self.assertEqual(url, usage_format.USAGE_URL)
            return {
                "rate_limit": {
                    "primary_window": {"used_percent": 11, "limit_window_seconds": 86400},
                    "secondary_window": {"used_percent": 92, "limit_window_seconds": 2592000,
                                         "reset_after_seconds": 21 * 86400 + 8 * 3600},
                },
                "rate_limit_reset_credits": {"available_count": 1},
            }

        with mock.patch.object(ca, "_read_keychain_auth", return_value=json.dumps(live)), \
                mock.patch.object(usage_format, "_request_json", side_effect=request), \
                mock.patch.object(usage_format.time, "time", return_value=now):
            rc, out, _err = self.run_capture(lambda: ca.main(["usage"]))
        self.assertEqual(rc, 0)
        text = ca._ANSI_RE.sub("", out)
        self.assertIn("SHORT USED", text)
        self.assertIn("LONG USED", text)
        cells = [cell.strip() for line in text.splitlines() if "business" in line for cell in line.split("│")]
        self.assertEqual(cells[5:10], ["11% · — (1d)", "92% · 21d 8h 0m (30d)", "1", "2d 0h",
                                       datetime.fromtimestamp(now).strftime("%H:%M")])

    def _voucher_usage(self, count):
        return usage_format.UsageSnapshot(
            hourly=usage_format.UsageWindow(percentage=12, reset_time=1_800_000_000, window_minutes=300),
            weekly=None,
            refreshed_at=1_700_000_000,
            error=None,
            reset_vouchers=usage_format.ResetVouchers(count),
        )

    def test_list_shows_reset_voucher_count_and_expiry_columns(self):
        self.write_auth(_auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        self.write_profile("work", _auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        soon = int(time.time()) + 11 * 86_400 + 4 * 3600 + 600
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(3)), \
                mock.patch.object(usage_format, "fetch_reset_credit_expiries", return_value=(soon,)) as expiries, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            rc = ca.cmd_list()
        text = ca._ANSI_RE.sub("", out.getvalue())
        self.assertEqual(rc, 0)
        self.assertIn("RESETS LEFT", text)
        self.assertIn("RESETS EXPIRE", text)
        self.assertIn("│ 3           │ 11d 4h        │", text)
        expiries.assert_called_once()

    def test_list_hides_reset_columns_when_count_unknown_and_skips_the_expiry_fetch(self):
        self.write_auth(_auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        self.write_profile("work", _auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(None)), \
                mock.patch.object(usage_format, "fetch_reset_credit_expiries") as expiries, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            ca.cmd_list()
        text = ca._ANSI_RE.sub("", out.getvalue())
        self.assertNotIn("RESETS LEFT", text)
        self.assertNotIn("RESETS EXPIRE", text)
        expiries.assert_not_called()

    def test_zero_vouchers_show_zero_and_expiry_dash(self):
        self.write_profile("work", _auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(0)), \
                mock.patch.object(usage_format, "fetch_reset_credit_expiries") as expiries, \
                mock.patch.object(ca, "_print_accounts_table") as table:
            self.run_capture(ca.cmd_list)
        row = table.call_args.args[0][0]
        self.assertEqual(ca._ANSI_RE.sub("", row["resets"]), "0")
        self.assertEqual(ca._ANSI_RE.sub("", row["reset_expiry"]), "—")
        expiries.assert_not_called()

    def test_expiry_lookup_failure_keeps_the_count_and_the_list_succeeds(self):
        self.write_profile("work", _auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(2)), \
                mock.patch.object(usage_format, "_request_json", return_value="network error"), \
                mock.patch.object(ca, "_print_accounts_table") as table:
            rc, _, _ = self.run_capture(ca.cmd_list)
        row = table.call_args.args[0][0]
        self.assertEqual(rc, 0)
        self.assertEqual(ca._ANSI_RE.sub("", row["resets"]), "2")
        self.assertEqual(ca._ANSI_RE.sub("", row["reset_expiry"]), "—")

    def test_json_carries_reset_vouchers_per_profile(self):
        self.write_profile("work", _auth_payload("acct-w", "<<hs:3519e7049274afbbf00c290e777aa039>>"))
        soon = int(time.time()) + 3 * 86_400
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(2)), \
                mock.patch.object(usage_format, "fetch_reset_credit_expiries", return_value=(soon,)):
            _rc, out, _err = self.run_capture(lambda: ca.main(["list", "--json"]))
        vouchers = json.loads(out)[0]["reset_vouchers"]
        self.assertEqual(vouchers["count"], 2)
        self.assertEqual([v["expires_at_unix"] for v in vouchers["vouchers"]], [soon])

    def test_autoswitch_probe_never_fetches_voucher_expiries(self):
        self.write_profile("alpha", _auth_payload("acct-a", "<<hs:2708f517277c0d800bc5c8b873c25c08>>"))
        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(3)), \
                mock.patch.object(usage_format, "fetch_reset_credit_expiries") as expiries:
            ca._autoswitch_probe("alpha")
        expiries.assert_not_called()

    def _credit_urls_requested_by(self, run_list):
        """URLs requested while *run_list* drives `codex-accounts list --json` in-process."""
        self.write_profile("work", _auth_payload("acct-w", "<<hs:6e87e4e5a3a34e088ba534725dd199c1>>"))
        urls = []

        def fake_request_json(url, *args, **kwargs):
            urls.append(url)
            return {"credits": []}

        with mock.patch.object(usage_format, "fetch_usage", return_value=self._voucher_usage(2)), \
                mock.patch.object(usage_format, "_request_json", side_effect=fake_request_json):
            run_list()
        return urls

    def test_plain_list_json_fetches_the_credit_listing(self):
        urls = self._credit_urls_requested_by(lambda: self.run_capture(lambda: ca.main(["list", "--json"])))
        self.assertEqual(urls, [usage_format.RESET_CREDITS_URL])

    def test_quota_reset_collection_skips_the_credit_listing(self):
        calls: list[dict] = []

        def run_in_process(argv, **kwargs):
            # quota_reset shells `python -m ai_accounts.codex_accounts list --json`; mirror its env in-process.
            calls.append(kwargs)
            self.assertEqual(argv[1:3], ["-m", "ai_accounts.codex_accounts"])
            out = io.StringIO()
            with mock.patch.dict(os.environ, kwargs["env"]), redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = ca.main(argv[3:])
            return subprocess.CompletedProcess(argv, rc, out.getvalue(), "")

        codex = next(p for p in PROVIDERS if p.key == "codex")
        snap = None

        def collect():
            nonlocal snap
            snap = quota_reset._collect_one(codex)

        with mock.patch.object(quota_reset.u, "run", side_effect=run_in_process):
            urls = self._credit_urls_requested_by(collect)
        # _collect_one swallows every exception, so assert on what the mock received and on the result.
        self.assertIsNotNone(snap)
        self.assertEqual(len(calls), 1)
        self.assertIn("env", calls[0])
        self.assertEqual(calls[0]["env"][usage_format.SKIP_RESET_EXPIRY_ENV], "1")
        self.assertEqual(urls, [])
        self.assertNotIn(usage_format.SKIP_RESET_EXPIRY_ENV, os.environ)

    def test_list_fetches_concurrently_without_swapping_rows(self):
        self.write_profile("a", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("b", _auth_payload("acct-b", "b@x.com"))
        both_started = threading.Barrier(2)

        def fetch(auth):
            both_started.wait(timeout=2)
            return usage_format.UsageSnapshot(
                usage_format.UsageWindow(
                    12 if auth["tokens"]["account_id"] == "acct-a" else 73, 2_000_000_000, 300
                ),
                None, 2_000_000_000, None,
            )

        with mock.patch.object(usage_format, "fetch_usage", side_effect=fetch), mock.patch.object(
            ca, "_print_accounts_table"
        ) as table:
            result, _, _ = self.run_capture(ca.cmd_list)
        self.assertEqual(result, 0)
        rows = table.call_args.args[0]
        self.assertEqual([row["profile"] for row in rows], ["a", "b"])
        self.assertIn("12%", rows[0]["usage_5h"])
        self.assertIn("73%", rows[1]["usage_5h"])

    def test_list_uses_active_claims_after_plan_and_token_rotation(self):
        parked = _auth_payload("acct-a", "me@example.com", plan="free", expires_in=-500)
        live = _auth_payload("acct-a", "me@example.com", plan="team", refresh_token="rt-live")
        live["tokens"]["id_token"] = _jwt({"name": "Live Member"})
        self.write_auth(live)
        profile = self.write_profile("work", parked)
        self.mark_current("work")
        with mock.patch.object(ca, "_print_accounts_table") as render:
            self.assertEqual(self.run_quiet(lambda: ca.cmd_list(fetch_usage=False)), 0)
        row, = render.call_args.args[0]
        self.assertEqual(row["account"], "Live Member <me@example.com>")
        self.assertEqual(ca._ANSI_RE.sub("", row["plan"]), "Business")
        self.assertEqual(row["account_id"], "acct-a")
        self.assertNotIn("expired", row["expires"].lower())
        self.assertIn("ACTIVE", row["status"])
        self.assertEqual(self.saved(profile), parked)

    def test_list_prefers_current_subscription_from_usage_response(self):
        self.write_profile("changed", _auth_payload("org", "me@example.com", plan="plus"))
        with mock.patch.object(usage_format, "_request_usage", return_value={"plan_type": "team"}):
            rc, table, _ = self.run_capture(ca.cmd_list)
            self.assertEqual(rc, 0)
            self.assertIn("Business", table)
            rc, result, _ = self.run_capture(lambda: ca.cmd_list(json_output=True))
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(result)[0]["plan"], "team")

    def test_list_shows_chatgpt_plan_type(self):
        self.write_profile("payg", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("member", _auth_payload("acct-b", "b@x.com", plan="team"))
        self.write_profile(
            "premium",
            _auth_payload("acct-c", "c@x.com", plan="self_serve_business_prolite"),
        )

        rc, out, _err = self.run_capture(lambda: ca.cmd_list(fetch_usage=False))
        self.assertEqual(rc, 0)
        text = ca._ANSI_RE.sub("", out)
        self.assertIn("PLAN", text)
        self.assertRegex(text, r"│ +member +│[^\n│]+│ +Business +│")
        self.assertRegex(text, r"│ +premium +│[^\n│]+│ +Business Premium +│")
        self.assertRegex(text, r"│ +payg +│[^\n│]+│ +— +│")

    def test_list_marks_active_and_fetches_each_profile_once(self):
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-stale"))
        # One payload for both copies: its JWT embeds time.time(), so two calls
        # can straddle a second boundary and differ.
        live_auth = _auth_payload("acct-a", "a@x.com", refresh_token="rt-live")
        active_profile = self.write_profile("active", live_auth)
        dupe_auth = _auth_payload("acct-a", "a@x.com", refresh_token="rt-dupe")
        duplicate_profile = self.write_profile("duplicate", dupe_auth)
        self.write_profile("other", _auth_payload("acct-b", "b@x.com", refresh_token="rt-other"))
        live_text = json.dumps(live_auth)

        with mock.patch.object(ca, "_read_keychain_auth", return_value=live_text), \
                mock.patch.object(
                    usage_format,
                    "fetch_usage",
                    return_value=usage_format.UsageSnapshot(
                        hourly=None,
                        weekly=None,
                        refreshed_at=None,
                        error=None,
                    ),
                ) as fetch_usage:
            rc, out, _err = self.run_capture(ca.cmd_list)

        self.assertEqual(rc, 0)
        self.assertEqual(fetch_usage.call_count, 3)
        text = ca._ANSI_RE.sub("", out)
        self.assertEqual(text.count("ACTIVE"), 1)
        self.assertEqual(text.count("SAME ACCT"), 1)
        self.assertEqual(self.saved(active_profile), json.loads(live_text))
        self.assertEqual(self.saved(duplicate_profile), dupe_auth)

    def test_list_keeps_the_last_reading_when_the_active_account_is_rate_limited(self):
        auth = _auth_payload("acct-a", "a@x.com", refresh_token="rt-a")
        self.write_auth(auth)
        self.write_profile("active", auth)
        now = int(time.time())
        good = usage_format.UsageSnapshot(None, usage_format.UsageWindow(73, now + 86400, 10080), now, None)
        limited = usage_format.UsageSnapshot(None, None, None, "HTTP 429 from usage endpoint")
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(usage_format, "fetch_usage", side_effect=[good, limited]):
            self.run_capture(ca.cmd_list)
            _rc, out, _err = self.run_capture(ca.cmd_list)
        row = next(line for line in ca._ANSI_RE.sub("", out).splitlines() if " active " in line)
        self.assertIn("73%", row)
        self.assertIn(" · ERR 429", row)

    def test_usage_shows_only_active_profile(self):
        active = _auth_payload("acct-a", "a@x.com", refresh_token="rt-a", plan="team")
        self.write_auth(active)
        self.write_profile("active", active)
        self.write_profile("other", _auth_payload("acct-b", "b@x.com", refresh_token="rt-b"))
        with mock.patch.object(
            usage_format, "_request_usage", return_value={"plan_type": "self_serve_business_prolite"}
        ) as request_usage:
            rc, out, _err = self.run_capture(ca.main, ["usage"])
        self.assertEqual(rc, 0)
        request_usage.assert_called_once_with(active["tokens"]["access_token"], "acct-a")
        text = ca._ANSI_RE.sub("", out)
        self.assertIn("Current Codex account", text)
        self.assertEqual(text.count("ACTIVE"), 1)
        self.assertNotIn("other", text)
        self.assertRegex(text, r"│ +active +│[^\n│]+│ +Business Premium +│")

    def test_usage_reports_when_no_active_profile(self):
        self.write_profile("saved", _auth_payload("acct-a", "a@x.com", refresh_token="rt-a"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc, out, err = self.run_capture(lambda: ca.cmd_list(only_active=True))
        text = ca._ANSI_RE.sub("", out + err)
        self.assertEqual(rc, 0)
        self.assertNotIn("PROFILE", text)  # no table rendered
        self.assertIn("No active Codex account", text)

    def test_list_does_not_refresh_or_retry_usage(self):
        # Given: a saved profile with a refresh token that would rotate if used.
        payload = _auth_payload("acct-w", "w@x.com", refresh_token="rt-old")
        profile = self.write_profile("work", payload)

        # When: list is rendered.
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca, "_oauth_refresh") as oauth_refresh, \
                mock.patch.object(
                    usage_format,
                    "fetch_usage",
                    return_value=usage_format.UsageSnapshot(
                        hourly=None,
                        weekly=None,
                        refreshed_at=None,
                        error="HTTP 401 from usage endpoint",
                    ),
                ) as fetch_usage:
            rc, out, _err = self.run_capture(ca.cmd_list)

        # Then: usage is attempted once, but token rotation is explicit-only.
        self.assertEqual(rc, 0)
        self.assertIn("work", out)
        fetch_usage.assert_called_once_with(payload)  # the profile's own tokens
        oauth_refresh.assert_not_called()
        self.assertEqual(self.saved(profile), payload)

    def test_list_does_not_surface_usage_relogin_state(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-dead"))

        with mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca, "_oauth_refresh") as oauth_refresh, \
                mock.patch.object(
                    usage_format,
                    "fetch_usage",
                    return_value=usage_format.UsageSnapshot(
                        hourly=None,
                        weekly=None,
                        refreshed_at=None,
                        error="HTTP 401 from usage endpoint",
                    ),
                ) as fetch_usage:
            rc, out, _err = self.run_capture(ca.cmd_list)

        text = ca._ANSI_RE.sub("", out)
        self.assertEqual(rc, 0)
        self.assertNotIn("RELOGIN", text)
        self.assertNotIn("ERR 401", text)
        fetch_usage.assert_called_once()
        oauth_refresh.assert_not_called()

    def test_refresh_all_summary_fetches_current_usage(self):
        self.write_profile("a", _auth_payload("acct-a", "a@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000})}
        usage = usage_format.UsageSnapshot(
            hourly=usage_format.UsageWindow(
                percentage=12,
                reset_time=1_800_000_000,
                window_minutes=300,
            ),
            weekly=usage_format.UsageWindow(
                percentage=34,
                reset_time=1_800_003_600,
                window_minutes=10_080,
            ),
            refreshed_at=1_700_000_000,
            error=None,
        )
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)), \
                mock.patch.object(usage_format, "fetch_usage", return_value=usage) as fetch_usage:
            rc, out, _err = self.run_capture(ca.cmd_refresh, "--all")

        self.assertEqual(rc, 0)
        self.assertIn("12%", out)
        self.assertIn("34%", out)
        fetch_usage.assert_called_once()

    def test_list_json_round_trips_profile_and_usage(self):
        # The plan rides along because quota-reset detection needs it to tell
        # a plan upgrade's rescaled percentage from a real reset.
        self.write_auth(_auth_payload("acct-w", "work@example.com", plan="team"))
        self.write_profile("work", _auth_payload("acct-w", "work@example.com", plan="team"))
        usage = usage_format.UsageSnapshot(
            hourly=usage_format.UsageWindow(percentage=12, reset_time=1_800_000_000, window_minutes=300),
            weekly=usage_format.UsageWindow(percentage=34, reset_time=1_800_003_600, window_minutes=10_080),
            refreshed_at=1_700_000_000,
            error=None,
        )
        with mock.patch.object(usage_format, "fetch_usage", return_value=usage):
            rc, out, _err = self.run_capture(lambda: ca.main(["list", "--json"]))

        self.assertEqual(rc, 0)
        self.assertNotIn("\033[", out)  # no ANSI in --json output
        entries = json.loads(out)
        self.assertEqual(
            entries,
            [
                {
                    "name": "work",
                    "active": True,
                    "usage": {
                        "hourly": {
                            "percent": 12,
                            "remaining_percent": 88,
                            "reset_time": 1_800_000_000,
                            "window_minutes": 300,
                        },
                        "weekly": {
                            "percent": 34,
                            "remaining_percent": 66,
                            "reset_time": 1_800_003_600,
                            "window_minutes": 10_080,
                        },
                        "refreshed_at": 1_700_000_000,
                        "error": None,
                    },
                    "no_quota_api": False,
                    "reset_vouchers": {"count": None, "expires_soonest": None, "vouchers": []},
                    "plan": "team",
                }
            ],
        )

    def test_usage_json_empty_array_when_no_active_profile(self):
        self.write_profile("saved", _auth_payload("acct-a", "a@x.com"))
        rc, out, _err = self.run_capture(lambda: ca.main(["usage", "--json"]))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), [])


class InteractiveSwitchTests(_CodexHomeMixin):
    def test_selects_valid_profile_by_number(self):
        # Given: two valid profiles plus expired and unreadable profiles.
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com", plan="pro"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", plan="team"))
        self.write_profile("expired", _auth_payload("acct-e", "e@x.com", expires_in=-3600))
        self.write_profile("broken", {"tokens": {}})

        # When: the user selects the second displayed valid profile.
        with mock.patch("builtins.input", return_value="2"), mock.patch.object(
            ca, "cmd_switch", return_value=0
        ) as switch:
            rc, out, _err = self.run_capture(ca.cmd_switch_interactive)

        # Then: only valid profiles are offered and the selected profile is switched.
        self.assertEqual(rc, 0)
        plain = ca._ANSI_RE.sub("", out)
        self.assertNotRegex(plain, r"(?m)^\s+PROFILE\s+ACCOUNT\s+PLAN$")
        self.assertRegex(plain, r"1\) personal\s+p@x.com\s+Pro")
        self.assertRegex(plain, r"2\) work\s+w@x.com\s+Business")
        self.assertNotIn("expired", out)
        self.assertNotIn("broken", out)
        switch.assert_called_once_with("work")

    def test_rejects_selection_outside_valid_profile_range(self):
        # Given: one valid profile.
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))

        # When: the user enters an unavailable number.
        with mock.patch("builtins.input", return_value="2"), mock.patch.object(
            ca, "cmd_switch", return_value=0
        ) as switch:
            rc = self.run_quiet(ca.cmd_switch_interactive)

        # Then: no switch occurs.
        self.assertEqual(rc, 1)
        switch.assert_not_called()

    def test_picker_stacks_fields_on_narrow_terminals(self):
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com", plan="pro"))
        with mock.patch("ai_accounts._present.layout_mode", return_value="narrow"), \
             mock.patch("builtins.input", return_value="1"), \
             mock.patch.object(ca, "cmd_switch", return_value=0):
            rc, out, _ = self.run_capture(ca.cmd_switch_interactive)
        plain = ca._ANSI_RE.sub("", out)
        self.assertEqual(rc, 0)
        self.assertIn("1) personal", plain)
        self.assertIn("ACCOUNT  p@x.com", plain)
        self.assertIn("PLAN     Pro", plain)

    def test_switch_without_name_opens_interactive_selection(self):
        # Given: the switch command has no explicit profile name.
        with mock.patch.object(ca, "cmd_switch_interactive", return_value=0) as interactive:
            # When: the command is dispatched.
            rc = ca.main(["switch"])

        # Then: the interactive selector handles it.
        self.assertEqual(rc, 0)
        interactive.assert_called_once_with()


class SwitchDaemonTests(_CodexHomeMixin):
    def setUp(self):
        super().setUp()
        socket = self.home / "app-server-control" / "app-server-control.sock"
        socket.parent.mkdir()
        socket.touch()  # Windows also represents the daemon rendezvous as a file.
        self.write_auth(_auth_payload("acct-old", "old@example.com"))
        self.write_profile("target", _auth_payload("acct-new", "new@example.com"))

    def test_switch_restarts_running_daemon_after_installing_target_auth(self):
        commands = []

        def run(command, *, timeout=None, **kwargs):
            commands.append(command)
            if command == ["codex", "app-server", "daemon", "restart"]:
                self.assertEqual(
                    json.loads((self.home / "auth.json").read_text(encoding="utf-8"))
                    ["tokens"]["account_id"], "acct-new",
                )
                # A busy Codex may take the full configured shutdown grace
                # (up to 300 seconds), then another 30 seconds to be ready.
                if timeout is not None and timeout <= 330:
                    raise subprocess.TimeoutExpired(command, timeout)
                return subprocess.CompletedProcess(command, 0, '{"status":"restarted"}', "")
            if command == ["codex", "app-server", "daemon", "version"]:
                return subprocess.CompletedProcess(command, 0, '{"status":"running"}', "")
            return subprocess.CompletedProcess(command, 0, "Logged in using ChatGPT", "")

        with mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run", side_effect=run):
            rc, out, _err = self.run_capture(ca.cmd_switch, "target")

        self.assertEqual(rc, 0)
        self.assertIn(["codex", "app-server", "daemon", "restart"], commands)
        self.assertIn("Restarting the shared Codex daemon to load this account…", out)
        self.assertIn("Switched Codex profile to", out)

    def test_switch_does_not_report_success_when_daemon_cannot_reload(self):
        for response, detail in (
            (subprocess.CompletedProcess([], 1, "", "private daemon log"), "exit code 1"),
            (subprocess.CompletedProcess([], 0, "invalid json", ""), "invalid response"),
            (subprocess.CompletedProcess([], 0, '{"status":"notRunning"}', ""), "did not confirm"),
            (subprocess.TimeoutExpired("codex", 30), "timed out"),
        ):
            with self.subTest(detail=detail), \
                    mock.patch.object(ca, "have", return_value=True), \
                    mock.patch.object(ca.subprocess, "run", side_effect=[
                        subprocess.CompletedProcess([], 0, '{"status":"running"}', ""),
                        response,
                    ]):
                rc, out, err = self.run_capture(ca.cmd_switch, "target")

                self.assertEqual(rc, 1)
                self.assertNotIn("Switched Codex profile to", out)
                self.assertIn("Credentials were saved", err)
                self.assertIn(detail, err)
                self.assertNotIn("private daemon log", err)
                self.assertIn("codex app-server daemon restart", err)

    @mock.patch.object(ca.platform, "system", new=lambda: "Darwin")
    def test_switch_refuses_to_restart_when_keychain_keeps_old_account(self):
        old = json.dumps(_auth_payload("acct-old", "old@example.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=old), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=False), \
                mock.patch.object(ca.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, '{"status":"running"}', ""),
                    subprocess.CompletedProcess([], 0, '{"status":"restarted"}', ""),
                    subprocess.CompletedProcess([], 0, "Logged in using ChatGPT", ""),
                ]) as run:
            rc, out, err = self.run_capture(ca.cmd_switch, "target")

        self.assertEqual(rc, 1)
        self.assertNotIn("Switched Codex profile to", out)
        self.assertIn("keychain", err)
        run.assert_not_called()

    @mock.patch.object(ca.platform, "system", new=lambda: "Darwin")
    def test_switch_refuses_to_restart_when_refreshed_keychain_write_fails(self):
        self.write_profile("target", _auth_payload(
            "acct-new", "new@example.com", expires_in=-3600,
        ))
        refreshed = {"access_token": _jwt({"exp": int(time.time()) + 864000}),
                     "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_read_keychain_auth", return_value="{}"), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=False), \
                mock.patch.object(ca, "_oauth_refresh", return_value=(refreshed, None)), \
                mock.patch.object(ca.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, '{"status":"running"}', ""),
                    subprocess.CompletedProcess([], 0, '{"status":"restarted"}', ""),
                    subprocess.CompletedProcess([], 0, "Logged in using ChatGPT", ""),
                ]) as run:
            rc, out, err = self.run_capture(ca.cmd_switch, "target")

        self.assertEqual(rc, 1)
        self.assertNotIn("Switched Codex profile to", out)
        self.assertIn("keychain", err)
        run.assert_not_called()


class SwitchStalenessTests(_CodexHomeMixin):
    """switch must not restore tokens codex has already rotated away.

    Codex rotates (and revokes) the refresh_token in auth.json during normal
    use. If switch blindly restores an old profile snapshot, it reactivates a
    revoked token — codex then fails MCP startup with HTTP 401 token_revoked.
    The guard: fold the live auth back into its own profile before overwriting.
    """

    def test_switch_syncs_outgoing_rotated_auth_back_to_its_profile(self):
        # Active account "work": codex rotated auth.json to a live refresh_token,
        # but the saved profile still holds the old (now-revoked) one.
        work_profile = self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-revoked")
        )
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-live"))
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))

        with mock.patch.object(ca, "have", return_value=False):
            rc = self.run_quiet(ca.cmd_switch, "personal")

        self.assertEqual(rc, 0)
        # The outgoing profile must now carry codex's live token, not the stale
        # one that would 401 on a later switch back.
        self.assertEqual(
            self.saved(work_profile)["tokens"]["refresh_token"], "rt-live"
        )

    def test_switch_back_restores_live_token_not_revoked_one(self):
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com", refresh_token="rt-p-old"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-w"))
        # personal is active; codex rotated its refresh_token in auth.json.
        self.write_auth(_auth_payload("acct-p", "p@x.com", refresh_token="rt-p-live"))

        with mock.patch.object(ca, "have", return_value=False):
            self.run_quiet(ca.cmd_switch, "work")      # switch away from personal
            self.run_quiet(ca.cmd_switch, "personal")  # switch back to personal

        auth = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(auth["tokens"]["refresh_token"], "rt-p-live")

    def test_switch_still_backs_up_previous_auth(self):
        previous = self.write_auth(_auth_payload("acct-w", "w@x.com")).read_text()
        stale = self.home / "backups" / "auth.json.backup"
        stale.parent.mkdir(parents=True)
        stale.write_text("{}", encoding="utf-8")
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))
        with mock.patch.object(ca, "have", return_value=False):
            rc = self.run_quiet(ca.cmd_switch, "personal")
        self.assertEqual(rc, 0)
        # The one latest backup lives in the credential store; old plaintext
        # backup files are pruned.
        self.assertEqual(self.stored("backup--codex"), previous)
        self.assertFalse(stale.exists())

    def test_switch_with_unmanaged_active_auth_does_not_crash(self):
        # Active auth matches no saved profile (raw `codex login`): nothing to
        # sync back, but switch must still succeed.
        self.write_auth(_auth_payload("acct-x", "x@x.com"))
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))
        with mock.patch.object(ca, "have", return_value=False):
            rc = self.run_quiet(ca.cmd_switch, "personal")
        self.assertEqual(rc, 0)
        auth = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(auth["tokens"]["account_id"], "acct-p")

    def test_switch_folds_back_keychain_live_tokens_not_stale_auth_json(self):
        # codex rotated the refresh_token in the keychain only; auth.json on
        # disk is stale. The outgoing profile must capture the live keychain
        # tokens, not the stale file bytes.
        work_profile = self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-profile-old")
        )
        self.write_auth(_auth_payload("acct-w", "w@x.com", refresh_token="rt-file-stale"))
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))
        live = json.dumps(_auth_payload("acct-w", "w@x.com", refresh_token="rt-keychain-live"))

        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=live), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True):
            rc = self.run_quiet(ca.cmd_switch, "personal")

        self.assertEqual(rc, 0)
        self.assertEqual(
            self.saved(work_profile)["tokens"]["refresh_token"], "rt-keychain-live"
        )

    def test_switch_folds_back_to_keychain_account_when_auth_json_is_another_account(self):
        # Given: Codex is using work from the keychain while auth.json is stale
        # enough to belong to a different saved account.
        work_profile = self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-profile-old")
        )
        stale_profile = self.write_profile(
            "stale", _auth_payload("acct-s", "s@x.com", refresh_token="rt-stale")
        )
        self.write_auth(json.loads(stale_profile.read_text()))
        self.write_profile("personal", _auth_payload("acct-p", "p@x.com"))
        live = json.dumps(
            _auth_payload("acct-w", "w@x.com", refresh_token="rt-keychain-live")
        )

        # When: switching away folds the active credentials back into a profile.
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=live), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True):
            rc = self.run_quiet(ca.cmd_switch, "personal")

        # Then: the actual keychain account keeps its rotated token.
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.saved(work_profile)["tokens"]["refresh_token"],
            "rt-keychain-live",
        )

    def test_workspace_id_alone_cannot_identify_a_rotated_login(self):
        saved = _auth_payload("org", "", refresh_token="rt-member-a")
        live = _auth_payload("org", "", refresh_token="rt-member-b")
        profile = self.write_profile("business", saved)
        self.mark_current("business")
        self.write_auth(live)

        self.assertIsNone(ca._active_profile())
        ca._copy_active_auth_to(profile)
        self.assertEqual(self.saved(profile), saved)

    def test_switch_between_workspaces_preserves_each_business_member(self):
        personal = _auth_payload("solo", "me@example.com", plan="plus", refresh_token="rt-p")
        business = _auth_payload("org", "me@example.com", plan="team", refresh_token="rt-b")
        colleague = _auth_payload("org", "other@example.com", plan="team", refresh_token="rt-c")
        self.write_profile("personal", personal)
        self.write_profile("business", business)
        other = self.write_profile("colleague", colleague)
        live = _auth_payload("org", "me@example.com", plan="team", refresh_token="rt-rotated")
        self.write_auth(live)
        self.mark_current("colleague")

        with mock.patch.object(ca, "have", return_value=False):
            for name, expected in (("personal", personal), ("business", live)):
                self.assertEqual(self.run_quiet(ca.main, ["switch", name]), 0)
                self.assertEqual(json.loads((self.home / "auth.json").read_text()), expected)
                self.assertEqual(ca._active_profile().stem, name)
        self.assertEqual(self.saved(other), colleague)

    def test_switch_keeps_same_account_profiles_separate(self):
        first = self.write_profile(
            "first", _auth_payload("acct-a", "a@x.com", refresh_token="rt-first-stale")
        )
        second = self.write_profile(
            "second", _auth_payload("acct-a", "a@x.com", refresh_token="rt-second")
        )
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-first-live"))
        marker = self.mark_current("first")

        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_switch, "second")

        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(first)["tokens"]["refresh_token"], "rt-first-live")
        self.assertEqual(self.saved(second)["tokens"]["refresh_token"], "rt-second")
        self.assertEqual(
            json.loads((self.home / "auth.json").read_text())["tokens"]["refresh_token"],
            "rt-second",
        )
        self.assertEqual(marker.read_text(), "second")

    def test_switch_folds_rotated_auth_into_exact_token_aliases(self):
        shared = _auth_payload("acct-a", "a@x.com", refresh_token="rt-shared-old")
        first = self.write_profile("first", shared)
        alias = self.write_profile("alias", shared)
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-live"))
        self.mark_current("first")
        self.write_profile("other", _auth_payload("acct-b", "b@x.com"))

        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            rc = self.run_quiet(ca.cmd_switch, "other")

        self.assertEqual(rc, 0)
        self.assertEqual(self.saved(first)["tokens"]["refresh_token"], "rt-live")
        self.assertEqual(self.saved(alias)["tokens"]["refresh_token"], "rt-live")


class SwitchExpiredFallbackTests(_CodexHomeMixin):
    """switch self-heals an expired restored token: refresh in place, and only
    escalate to an interactive re-login when the refresh_token is itself dead."""

    def test_fresh_token_skips_refresh_entirely(self):
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_oauth_refresh") as refresh:
            rc = self.run_quiet(ca.cmd_switch, "work")
        self.assertEqual(rc, 0)
        refresh.assert_not_called()  # non-expired → no network

    def test_expired_token_with_live_refresh_token_auto_refreshes(self):
        self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-work", expires_in=-3600)
        )
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}), "refresh_token": "rt-fresh"}
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)) as refresh, \
                mock.patch.object(ca, "cmd_login_switch") as relogin:
            rc = self.run_quiet(ca.cmd_switch, "work")

        self.assertEqual(rc, 0)
        refresh.assert_called_once()
        relogin.assert_not_called()  # refresh sufficed, no browser login
        auth = json.loads((self.home / "auth.json").read_text())
        self.assertEqual(auth["tokens"]["refresh_token"], "rt-fresh")
        # rotated token mirrored back to the profile so it stays live
        prof = self.saved(self.home / "accounts" / "work.json")
        self.assertEqual(prof["tokens"]["refresh_token"], "rt-fresh")

    def test_expired_token_with_revoked_refresh_token_leaves_login_untouched(self):
        self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-dead", expires_in=-3600)
        )
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(
                    ca, "_oauth_refresh", return_value=(None, "HTTP 401 from token endpoint")
                ), \
                mock.patch.object(ca, "cmd_login_switch", return_value=0) as relogin:
            rc = self.run_quiet(ca.cmd_switch, "work")

        relogin.assert_not_called()
        self.assertEqual(rc, 1)

    def test_expired_token_network_error_does_not_relogin(self):
        self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", expires_in=-3600)
        )
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(
                    ca, "_oauth_refresh", return_value=(None, "network error: timed out")
                ), \
                mock.patch.object(ca, "cmd_login_switch") as relogin:
            rc = self.run_quiet(ca.cmd_switch, "work")

        self.assertEqual(rc, 1)  # switching must not activate an expired target
        relogin.assert_not_called()  # transient blip must not pop a browser

    def test_expired_token_server_5xx_does_not_relogin(self):
        self.write_profile(
            "work", _auth_payload("acct-w", "w@x.com", expires_in=-3600)
        )
        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(
                    ca, "_oauth_refresh", return_value=(None, "HTTP 503 from token endpoint")
                ), \
                mock.patch.object(ca, "cmd_login_switch") as relogin:
            rc = self.run_quiet(ca.cmd_switch, "work")

        self.assertEqual(rc, 1)
        relogin.assert_not_called()  # 5xx is transient, not a revoked token


@mock.patch.object(ca.platform, "system", new=lambda: "Darwin")
class KeychainMirrorTests(_CodexHomeMixin):
    """On macOS codex reads its OAuth credentials from the login keychain
    ("Codex Auth") in preference to auth.json. Any write to the active auth
    MUST mirror into that keychain item, or codex keeps using the old account.

    We never *create* a keychain item that codex didn't already have: if no
    item exists (Linux, older codex, or a fresh test home) auth.json is the
    source of truth and we leave the keychain alone.
    """

    def test_keychain_account_is_deterministic_home_hash(self):
        acct = ca._keychain_account()
        self.assertIsNotNone(acct)
        self.assertTrue(acct.startswith("cli|"))
        self.assertEqual(acct, ca._keychain_account())  # stable
        self.assertEqual(len(acct), len("cli|") + 16)

    def test_keychain_account_is_none_off_macos(self):
        with mock.patch.object(ca.platform, "system", return_value="Linux"):
            self.assertIsNone(ca._keychain_account())

    def test_switch_mirrors_new_auth_into_existing_keychain_item(self):
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        self.write_profile("personal", _auth_payload("acct-p", "personal@x.com"))

        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value="{}"), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True) as write_kc:
            rc = self.run_quiet(ca.cmd_switch, "personal")

        self.assertEqual(rc, 0)
        write_kc.assert_called_once()
        written = json.loads(write_kc.call_args.args[0])
        self.assertEqual(written["tokens"]["account_id"], "acct-p")

    def test_switch_does_not_create_keychain_item_when_absent(self):
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        self.write_profile("personal", _auth_payload("acct-p", "personal@x.com"))

        with mock.patch.object(ca, "have", return_value=False), \
                mock.patch.object(ca, "_read_keychain_auth", return_value=None), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True) as write_kc:
            rc = self.run_quiet(ca.cmd_switch, "personal")

        self.assertEqual(rc, 0)
        write_kc.assert_not_called()

    def test_active_refresh_mirrors_into_keychain(self):
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}), "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)), \
                mock.patch.object(ca, "_read_keychain_auth", return_value="{}"), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True) as write_kc:
            rc = self.run_quiet(ca.cmd_refresh, None)
        self.assertEqual(rc, 0)
        self.assertTrue(write_kc.called)
        written = json.loads(write_kc.call_args.args[0])
        self.assertEqual(written["tokens"]["refresh_token"], "rt-new")

    def test_refreshing_inactive_profile_never_touches_keychain(self):
        # auth.json is a different account than the profile being refreshed.
        self.write_auth(_auth_payload("acct-p", "p@x.com"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000})}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)), \
                mock.patch.object(ca, "_read_keychain_auth", return_value="{}"), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True) as write_kc:
            self.run_quiet(ca.cmd_refresh, "work")
        write_kc.assert_not_called()

    def test_refresh_profile_active_syncback_mirrors_into_keychain(self):
        # Direction here is profile → active: "work" is refreshed from its own
        # saved refresh_token, then folded into the currently-active auth.json
        # (same account). Those rotated tokens must land in the keychain too.
        self.write_auth(_auth_payload("acct-w", "w@x.com"))
        self.write_profile("work", _auth_payload("acct-w", "w@x.com", refresh_token="rt-old"))
        new = {"access_token": _jwt({"exp": int(time.time()) + 864000}), "refresh_token": "rt-new"}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(new, None)), \
                mock.patch.object(ca, "_read_keychain_auth", return_value="{}"), \
                mock.patch.object(ca, "_write_keychain_auth", return_value=True) as write_kc:
            rc = self.run_quiet(ca.cmd_refresh, "work")

        self.assertEqual(rc, 0)
        write_kc.assert_called_once()
        written = json.loads(write_kc.call_args.args[0])
        self.assertEqual(written["tokens"]["refresh_token"], "rt-new")

    def test_read_active_claims_prefers_keychain_over_auth_json(self):
        # auth.json says acct-file, keychain says acct-kc → codex uses keychain.
        self.write_auth(_auth_payload("acct-file", "file@x.com"))
        kc_secret = json.dumps(_auth_payload("acct-kc", "keychain@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=kc_secret):
            claims = ca._read_active_claims()
        self.assertEqual(claims["email"], "keychain@x.com")

    def test_read_active_claims_falls_back_to_auth_json(self):
        self.write_auth(_auth_payload("acct-file", "file@x.com"))
        with mock.patch.object(ca, "_read_keychain_auth", return_value=None):
            claims = ca._read_active_claims()
        self.assertEqual(claims["email"], "file@x.com")


class MainDispatchTests(_CodexHomeMixin):
    def test_who_and_current_show_business_premium_label(self):
        self.write_auth(_auth_payload("acct-a", "a@x.com", plan="self_serve_business_prolite"))

        with mock.patch.object(ca, "have", return_value=False):
            for command in ("who", "current"):
                with self.subTest(command=command):
                    rc, out, _err = self.run_capture(ca.main, [command])
                    self.assertEqual(rc, 0)
                    self.assertRegex(ca._ANSI_RE.sub("", out), r"Plan +: Business Premium(?: +│|\n)")

    def test_main_routes_refresh_and_sync(self):
        with mock.patch.object(ca, "cmd_refresh", return_value=0) as refresh, \
                mock.patch.object(ca, "cmd_sync", return_value=0) as sync:
            self.assertEqual(ca.main(["refresh", "work"]), 0)
            refresh.assert_called_once_with("work")
            self.assertEqual(ca.main(["refresh"]), 0)
            refresh.assert_called_with(None)
            self.assertEqual(ca.main(["sync"]), 0)
            sync.assert_called_once_with()

    def test_help_behaves_like_dash_h_and_dash_dash_help(self):
        rc_help, out_help, _err = self.run_capture(ca.main, ["help"])
        rc_h, out_h, _err = self.run_capture(ca.main, ["-h"])
        rc_dd, out_dd, _err = self.run_capture(ca.main, ["--help"])

        self.assertEqual((rc_help, rc_h, rc_dd), (0, 0, 0))
        self.assertEqual(out_help, out_h)
        self.assertEqual(out_help, out_dd)
        self.assertIn("USAGE", out_help)

    def test_main_routes_autoswitch(self):
        # Given: cmd_autoswitch is the handler for the "autoswitch" subcommand
        # When: main() dispatches "autoswitch"
        with mock.patch.object(ca, "cmd_autoswitch", return_value=0) as auto:
            rc = ca.main(["autoswitch"])
        # Then: it delegates to cmd_autoswitch (not the unknown-command fallback)
        auto.assert_called_once_with()
        self.assertEqual(rc, 0)


class AutoswitchCommandTests(_CodexHomeMixin):
    """cmd_autoswitch supplies codex-specific data to the shared engine."""

    def setUp(self):
        super().setUp()
        self.aw_config = self.home / "config.json"
        env = mock.patch.dict(
            os.environ, {"AI_ACCOUNTS_CONFIG_JSON": str(self.aw_config)}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)

    def _enable_autoswitch(self, **overrides) -> None:
        from ai_accounts import autoswitch as aw

        cfg = {"enabled": True, "notify": "none", "switch_when_used_pct": 90}
        cfg.update(overrides)
        aw.save_config(cfg)

    @staticmethod
    def _snapshot(used_pct=None, error=None) -> usage_format.UsageSnapshot:
        """A snapshot reporting *used_pct* in BOTH quota windows.

        Which window the trigger reads is a config choice (``switch_window``),
        so a fixture that filled only one would make every test here pass or
        fail on that setting instead of on the behaviour under test. The two
        tests that do care about the window build their own snapshots.
        """
        def window(minutes: int) -> usage_format.UsageWindow | None:
            if used_pct is None:
                return None
            return usage_format.UsageWindow(
                percentage=used_pct, reset_time=None, window_minutes=minutes
            )

        return usage_format.UsageSnapshot(
            hourly=window(60), weekly=window(7 * 24 * 60), refreshed_at=1, error=error
        )

    def test_the_weekly_window_decides_when_the_5h_window_is_unavailable(self):
        # Given: the shape a real account hits — codex reports no 5-hour figure
        # (the table shows "—") while the weekly quota is 93% spent, and a
        # spare account is fresh. Default config: no `switch_window` written.
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com"))
        self.mark_current("alpha")

        def fake_fetch(path):
            pct = 93 if _probed(path) == "alpha" else 5
            return usage_format.UsageSnapshot(
                hourly=None,
                weekly=usage_format.UsageWindow(
                    percentage=pct, reset_time=None, window_minutes=7 * 24 * 60
                ),
                refreshed_at=1,
                error=None,
            )

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch:
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        # Then: it switches on the weekly figure instead of reporting "could
        # not determine usage" because only the 5-hour window was missing
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("beta", restart_daemon=False)
        self.assertNotIn("Could not determine usage", out + err)

    def test_switch_window_5h_reads_the_short_window_not_the_weekly_one(self):
        # Given: a user who opted back into the 5-hour window, an active
        # account whose 5h is fine but whose weekly is spent, and a spare
        self._enable_autoswitch(switch_window="5h")
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com"))
        self.mark_current("alpha")

        def fake_fetch(path):
            return usage_format.UsageSnapshot(
                hourly=usage_format.UsageWindow(
                    percentage=10, reset_time=None, window_minutes=60
                ),
                weekly=usage_format.UsageWindow(
                    percentage=99, reset_time=None, window_minutes=7 * 24 * 60
                ),
                refreshed_at=1,
                error=None,
            )

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch") as switch:
            rc = self.run_quiet(ca.cmd_autoswitch)

        # Then: the spent weekly quota is ignored — their chosen window has room
        self.assertEqual(rc, 0)
        switch.assert_not_called()

    def test_rotated_active_login_switches_when_either_window_reaches_100(self):
        self._enable_autoswitch(switch_when_used_pct=100, switch_window="either")
        stale = _auth_payload("acct-a", "alpha@example.com", expires_in=-1)
        live = _auth_payload("acct-a", "alpha@example.com")
        spare = _auth_payload("acct-b", "beta@example.com")
        self.write_auth(live)
        self.write_profile("alpha", stale)
        self.write_profile("beta", spare)
        self.mark_current("alpha")

        usage_by_token = {
            stale["tokens"]["access_token"]: "HTTP 401 from usage endpoint",
            live["tokens"]["access_token"]: (100, 20),
            spare["tokens"]["access_token"]: (0, 5),
        }

        def request_usage(token, account_id):
            usage = usage_by_token[token]
            if isinstance(usage, str):
                return usage
            hourly, weekly = usage
            return {
                "rate_limit": {
                    "primary_window": {"used_percent": hourly, "limit_window_seconds": 18_000},
                    "secondary_window": {"used_percent": weekly, "limit_window_seconds": 604_800},
                },
            }

        with mock.patch.object(usage_format, "_request_usage", side_effect=request_usage), \
                mock.patch.object(ca, "have", return_value=False):
            rc = self.run_quiet(ca.cmd_autoswitch)

        self.assertEqual(rc, 0)
        saved_login = json.loads((self.home / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_login["tokens"]["account_id"], "acct-b")

    def test_scheduled_switch_uses_the_next_tick_after_quota_runs_out(self):
        self._enable_autoswitch(
            switch_when_used_pct=100,
            switch_window="either",
            token_refresh=False,
            reset_notify=False,
            reset_expiry_notify=False,
        )
        self.write_auth(_auth_payload("acct-a", "alpha@example.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "alpha@example.com"))
        self.write_profile("beta", _auth_payload("acct-b", "beta@example.com"))
        self.mark_current("alpha")
        auth_path = self.home / "auth.json"
        now = int(time.time())
        active_used = 99

        def fetch(auth):
            return usage_format.UsageSnapshot(
                hourly=usage_format.UsageWindow(
                    percentage=active_used if _probed(auth) == "alpha" else 0,
                    reset_time=None,
                    window_minutes=300,
                ),
                weekly=usage_format.UsageWindow(5, None, 10_080),
                refreshed_at=now,
                error=None,
            )

        with (
            mock.patch.object(usage_format, "fetch_usage", side_effect=fetch),
            mock.patch.object(ca, "have", return_value=False),
        ):
            with mock.patch.object(time, "time", return_value=now):
                self.run_quiet(autoswitch_timer.run_once, ca.cmd_autoswitch)
            self.assertEqual(_probed(json.loads(auth_path.read_text(encoding="utf-8"))), "alpha")

            active_used = 100
            with mock.patch.object(time, "time", return_value=now + 5 * 60):
                self.run_quiet(autoswitch_timer.run_once, ca.cmd_autoswitch)

        self.assertEqual(_probed(json.loads(auth_path.read_text(encoding="utf-8"))), "beta")

    def test_candidates_are_probed_via_their_own_file_never_the_live_auth(self):
        # Given: two profiles, both at/above the switch threshold (no qualifying candidate)
        self._enable_autoswitch()
        # The live auth carries a rotated token the alpha profile does not.
        self.write_auth(_auth_payload("acct-a", "a@x.com", refresh_token="rt-live"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com", refresh_token="rt-alpha"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com", refresh_token="rt-beta"))
        self.mark_current("alpha")
        before = ca._auth_file().read_text(encoding="utf-8")

        probed: list[str] = []

        def fake_fetch(auth):
            probed.append(auth["tokens"]["refresh_token"])
            return self._snapshot(95 if _probed(auth) == "alpha" else 92)

        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch") as switch:
            rc = self.run_quiet(ca.cmd_autoswitch)

        # The active quota uses the live login; the candidate uses its saved token.
        self.assertEqual(rc, 0)
        self.assertEqual(probed, ["rt-live", "rt-beta"])
        switch.assert_not_called()
        self.assertEqual(ca._auth_file().read_text(encoding="utf-8"), before)

    def test_a_candidate_probe_error_is_skipped_without_crashing(self):
        # Given: active is over threshold; beta errors on probe, gamma genuinely qualifies
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com"))
        self.write_profile("gamma", _auth_payload("acct-g", "g@x.com"))
        self.mark_current("alpha")

        def fake_fetch(path):
            if _probed(path) == "alpha":
                return self._snapshot(95)
            if _probed(path) == "beta":
                return self._snapshot(error="HTTP 401 from usage endpoint")
            return self._snapshot(10)  # gamma: genuinely below threshold

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch:
            rc = self.run_quiet(ca.cmd_autoswitch)

        # Then: it does not crash, skips the errored candidate, and still finds gamma
        # (this also proves (d): the triggered switch delegates to cmd_switch with
        # the chosen target's name, not a duplicated switch implementation)
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("gamma", restart_daemon=False)

    def test_disabled_config_is_a_clear_no_op_with_zero_probes(self):
        # Given: auto-switch is NOT enabled (default config — nothing written)
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.mark_current("alpha")

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage") as fetch:
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        # Then: no usage probe ever happens, and the user sees a clear reason why
        self.assertEqual(rc, 0)
        fetch.assert_not_called()
        self.assertIn("Auto-switch is disabled", out + err)

    def test_a_switch_is_rendered_readably_naming_both_profiles(self):
        # Given: active is over threshold and a clear lower-usage candidate exists
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com"))
        self.mark_current("alpha")

        def fake_fetch(path):
            return self._snapshot(95 if _probed(path) == "alpha" else 10)

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0):
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        # Then: the user sees both profile names, readably, not just a bare reason code
        self.assertEqual(rc, 0)
        combined = out + err
        self.assertIn("alpha", combined)
        self.assertIn("beta", combined)
        self.assertNotEqual(combined.strip(), "switched")

    def test_no_candidate_is_rendered_readably_naming_the_active_profile(self):
        # Given: active is over threshold and every other profile is too
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@x.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@x.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@x.com"))
        self.mark_current("alpha")

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", return_value=self._snapshot(95)):
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        # Then: the user sees a readable "no account to switch to" explanation
        self.assertEqual(rc, 0)
        combined = out + err
        self.assertIn("alpha", combined)
        self.assertNotEqual(combined.strip(), "no_candidate")


    # ── restart ladder ───────────────────────────────────────────────────────

    def _given_a_switch_is_due(self) -> None:
        """alpha is active and exhausted; beta is a clear lower-usage candidate.

        Also pins "no keychain item", which is what makes the ``subprocess.run``
        assertions below exact: reading the active auth otherwise shells out to
        a read-only ``security find-generic-password`` lookup.
        """
        keychain = mock.patch.object(ca, "_read_keychain_auth", return_value=None)
        keychain.start()
        self.addCleanup(keychain.stop)
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@example.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@example.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@example.com"))
        self.mark_current("alpha")

    def _fetch_alpha_exhausted(self, path):
        return self._snapshot(95 if _probed(path) == "alpha" else 10)

    def test_an_unattended_switch_restarts_the_shared_daemon(self):
        self._given_a_switch_is_due()
        socket = self.home / "app-server-control" / "app-server-control.sock"
        socket.parent.mkdir()
        socket.touch()

        def run(command, **kwargs):
            if command == ["codex", "app-server", "daemon", "version"]:
                return subprocess.CompletedProcess(command, 0, '{"status":"running"}', "")
            if command == ["codex", "app-server", "daemon", "restart"]:
                self.assertEqual(
                    json.loads((self.home / "auth.json").read_text(encoding="utf-8"))
                    ["tokens"]["account_id"], "acct-b",
                )
                return subprocess.CompletedProcess(command, 0, '{"status":"restarted"}', "")
            return subprocess.CompletedProcess(command, 0, "Logged in using ChatGPT", "")

        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run", side_effect=run):
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        self.assertEqual(rc, 0)
        self.assertIn("Restarting the shared Codex daemon to load this account…", out)
        self.assertIn("Auto-switched Codex account", out)
        self.assertNotIn("restart your session", out + err)

    def test_an_interactive_switch_resumes_the_last_session_in_a_new_process(self):
        # Given: a switch is due and the command is attached to a terminal
        self._given_a_switch_is_due()
        spawned: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            spawned.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        # When: cmd_autoswitch runs with a stdout that is a tty
        out, err = _TtyStringIO(), io.StringIO()
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "cmd_switch", return_value=0), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run", side_effect=fake_run), \
                redirect_stdout(out), redirect_stderr(err):
            rc = ca.cmd_autoswitch()

        # Then: exactly one NEW codex session was started to continue the last
        # conversation — nothing was signalled, killed or otherwise touched
        self.assertEqual(rc, 0)
        self.assertEqual(spawned, [["codex", "resume", "--last"]])

    def test_an_unattended_switch_spawns_nothing_and_says_to_restart_by_hand(self):
        # Given: a switch is due, but nothing is attached to a terminal
        self._given_a_switch_is_due()

        # When: cmd_autoswitch runs (run_capture's plain StringIO is not a tty)
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "cmd_switch", return_value=0), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run") as spawn:
            rc, out, err = self.run_capture(ca.cmd_autoswitch)

        # Then: a background poll spawns NOTHING, and the user is told to
        # restart by hand instead
        self.assertEqual(rc, 0)
        spawn.assert_not_called()
        self.assertIn("restart your session", out + err)

    def test_a_failed_resume_does_not_turn_a_successful_switch_into_a_failure(self):
        # Given: a switch is due on a terminal, but the resume command fails
        self._given_a_switch_is_due()

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(args=cmd, returncode=1)

        # When: cmd_autoswitch runs
        out, err = _TtyStringIO(), io.StringIO()
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "cmd_switch", return_value=0), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run", side_effect=fake_run), \
                redirect_stdout(out), redirect_stderr(err):
            rc = ca.cmd_autoswitch()

        # Then: the switch already happened, so it still reports success — and
        # falls back to telling the user to restart manually
        combined = out.getvalue() + err.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("alpha", combined)
        self.assertIn("beta", combined)
        self.assertIn("restart your session", combined)

    def test_a_candidate_reporting_an_error_is_skipped_even_when_it_has_a_window(self):
        # Given: beta's snapshot carries BOTH a probe error and a usage window
        # low enough to make it the emptiest candidate; gamma is honestly free
        self._enable_autoswitch()
        self.write_auth(_auth_payload("acct-a", "a@example.com"))
        self.write_profile("alpha", _auth_payload("acct-a", "a@example.com"))
        self.write_profile("beta", _auth_payload("acct-b", "b@example.com"))
        self.write_profile("gamma", _auth_payload("acct-g", "g@example.com"))
        self.mark_current("alpha")

        def fake_fetch(path):
            if _probed(path) == "alpha":
                return self._snapshot(95)
            if _probed(path) == "beta":
                return self._snapshot(10, error="HTTP 500 from usage endpoint")
            return self._snapshot(20)

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.usage_format, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch:
            rc = self.run_quiet(ca.cmd_autoswitch)

        # Then: the errored candidate is skipped on the strength of its error
        # alone — a window that came back with an error is not trustworthy data
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("gamma", restart_daemon=False)

if __name__ == "__main__":
    unittest.main()


class KeychainIsolationTests(_CodexHomeMixin):
    """The suite must never write into the real macOS login keychain.

    codex mirrors the active auth into service "Codex Auth" keyed by an account
    derived from CODEX_HOME. Tests point CODEX_HOME at a fresh temp dir, so an
    unmocked mirror writes a NEW junk item on every single run -- 356 of them had
    accumulated in the developer's real keychain before this guard existed.
    """

    def test_a_keychain_backed_save_records_the_write_instead_of_executing_it(self):
        # Given: a keychain-backed codex login (auth.json absent, keychain holds it)
        secret = json.dumps(_auth_payload(email="user@example.com", account_id="acct-test"))
        # When: saving a profile, which mirrors the active auth back to the keychain
        with mock.patch.object(ca, "_read_keychain_auth", return_value=secret):
            self.run_quiet(ca.cmd_save, "test")
        # Then: the mixin captured the write; no real `security` process ran
        self.assertTrue(
            hasattr(self, "keychain_writes"),
            "_CodexHomeMixin must neutralise _write_keychain_auth so the real "
            "login keychain is never written to by the test suite",
        )
