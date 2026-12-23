from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from ai_accounts import claude_accounts as ca
from ai_accounts import claude_usage as cu
from ai_accounts import profile_secrets as ps

# Env vars a running Claude Code session exports into every command it spawns.
# The suite itself may well be running inside one — which is exactly the case
# the resume exclusion must refuse.
_CLAUDE_SESSION_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID")


class _TtyStringIO(io.StringIO):
    """A capture buffer that reports itself as a terminal.

    ``cmd_autoswitch`` reads ``sys.stdout.isatty()`` to decide whether there is
    a session to restart into; a plain StringIO is correctly seen as unattended.
    """

    def isatty(self) -> bool:
        return True

def _oauth(
    *,
    access: str = "at-1",
    refresh: str = "rt-1",
    expires_in_ms: int = 3600 * 1000,
    sub: str = "Max",
    tier: str = "default_claude_max_20x",
) -> dict:
    return {
        "accessToken": access,
        "refreshToken": refresh,
        "expiresAt": int(time.time() * 1000) + expires_in_ms,
        "scopes": ["user:profile", "user:inference"],
        "subscriptionType": sub,
        "rateLimitTier": tier,
    }


class EnvelopeTests(unittest.TestCase):
    def test_extract_reads_account_from_either_shape(self) -> None:
        oauth = _oauth()
        self.assertEqual(ca._extract_oauth({"mcpOAuth": {}, "claudeAiOauth": oauth}), oauth)
        self.assertEqual(ca._extract_oauth(oauth), oauth)  # bare blob
        self.assertIsNone(ca._extract_oauth({"nope": 1}))

    def test_inject_preserves_unrelated_keys(self) -> None:
        env = {"mcpOAuth": {"srv": {"token": "keep-me"}}, "claudeAiOauth": _oauth()}
        new = _oauth(access="at-2", refresh="rt-2")
        merged = ca._inject_oauth(json.dumps(env), new)
        self.assertEqual(merged["claudeAiOauth"], new)
        self.assertEqual(merged["mcpOAuth"], env["mcpOAuth"])

    def test_inject_replaces_a_bare_store_wholesale(self) -> None:
        new = _oauth(access="at-2")
        self.assertEqual(ca._inject_oauth(json.dumps(_oauth()), new), new)


class ClaimsTests(unittest.TestCase):
    def test_claims_expose_plan_and_millisecond_expiry(self) -> None:
        claims = ca._claims_from_oauth(_oauth(sub="Max", expires_in_ms=7_200_000))
        self.assertEqual(claims["plan"], "Max")
        self.assertTrue(claims["refreshable"])
        expiry = claims["expires_epoch"]
        self.assertIsInstance(expiry, int)
        self.assertAlmostEqual(int(expiry or 0), int(time.time()) + 7200, delta=5)

    def test_claims_lines_never_leak_tokens(self) -> None:
        oauth = _oauth(access="SECRET-ACCESS", refresh="SECRET-REFRESH")
        text = ca._ANSI_RE.sub("", "\n".join(ca._claims_lines(ca._claims_from_oauth(oauth))))
        self.assertIn("Max", text)
        self.assertNotIn("SECRET-ACCESS", text)
        self.assertNotIn("SECRET-REFRESH", text)

    def test_plan_cell_appends_rate_multiplier(self) -> None:
        # A Team seat rate-limited at max_5x reads as "Team · 5x" so it is
        # distinguishable from, say, a Max 20x seat at a glance.
        claims = ca._claims_from_oauth(_oauth(sub="team", tier="default_claude_max_5x"))
        self.assertEqual(ca._plan_cell(claims), "Team · 5x")
        big = ca._claims_from_oauth(_oauth(sub="Max", tier="default_claude_max_20x"))
        self.assertEqual(ca._plan_cell(big), "Max · 20x")

    def test_plan_cell_without_multiplier_shows_plan_only(self) -> None:
        claims = ca._claims_from_oauth(_oauth(sub="pro", tier="default_claude_pro"))
        self.assertEqual(ca._plan_cell(claims), "Pro")

    def test_claims_lines_surface_refresh_token_expiry_with_color_by_recency(self) -> None:
        # Given: a refresh token that expires in the future
        future_ms = int(time.time() * 1000) + 3600_000
        oauth = _oauth()
        oauth["refreshTokenExpiresAt"] = future_ms
        lines = ca._claims_lines(ca._claims_from_oauth(oauth))
        future_line = next(line for line in lines if "Refreshable until" in line)
        # Then: the line is present and not colored red (not yet expired)
        self.assertNotIn(ca.RED, future_line)

        # Given: a refresh token that already expired
        past_ms = int(time.time() * 1000) - 3600_000
        oauth["refreshTokenExpiresAt"] = past_ms
        lines = ca._claims_lines(ca._claims_from_oauth(oauth))
        past_line = next(line for line in lines if "Refreshable until" in line)
        # Then: flagged red — this is the date the account actually dies on
        self.assertIn(ca.RED, past_line)

    def test_list_expiry_reports_refreshable_over_soon(self) -> None:
        # A near-expiry access token that is refreshable must not read as "soon":
        # Claude Code auto-renews it, so the AUTH column shows the date in green, no suffix.
        soon = ca._claims_from_oauth(_oauth(expires_in_ms=60 * 1000))
        text, color = ca._list_expiry_status(soon)
        self.assertEqual(color, ca.GREEN)
        self.assertNotIn("soon", text)
        # Without a refresh token the imminent access-token expiry still shows.
        text, color = ca._list_expiry_status({**soon, "refreshable": False})
        self.assertIn("soon", text)
        self.assertEqual(color, ca.YELLOW)


class StoragePathTests(unittest.TestCase):
    def test_default_storage_is_central_ai_accounts(self) -> None:
        # Profile store defaults OUTSIDE ~/.claude so a dotfiles repo of the
        # app dotdir can never accidentally commit OAuth token snapshots.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(ca.Path, "home", return_value=home),
            ):
                self.assertEqual(ca._claude_home(), home / ".claude")
                self.assertEqual(ca._account_dir(), home / ".ai-accounts" / "claude" / "accounts")
                self.assertEqual(ca._creds_file(), home / ".claude" / ".credentials.json")

    def test_legacy_store_migrates_to_central_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / ".claude" / "accounts"
            legacy.mkdir(parents=True)
            (legacy / "work.json").write_text("{}", encoding="utf-8")
            (legacy / ".current-profile").write_text("work", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(ca.Path, "home", return_value=home),
                redirect_stderr(io.StringIO()),
            ):
                moved = ca._account_dir()
            self.assertEqual(moved, home / ".ai-accounts" / "claude" / "accounts")
            self.assertTrue((moved / "work.json").is_file())
            self.assertEqual((moved / ".current-profile").read_text(), "work")
            self.assertFalse(legacy.exists())

    def test_config_dir_override(self) -> None:
        with (
            mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/x/cfg"}, clear=True),
            mock.patch.object(ca.Path, "home", side_effect=AssertionError("home queried")),
        ):
            self.assertEqual(ca._creds_file(), Path("/x/cfg/.credentials.json"))


class UsageParsingTests(unittest.TestCase):
    def test_parse_iso8601_with_fractional_seconds(self) -> None:
        self.assertIsInstance(cu._parse_iso8601("2025-07-20T10:30:00.000Z"), int)
        self.assertIsNone(cu._parse_iso8601("not-a-date"))
        self.assertIsNone(cu._parse_iso8601(None))

    def test_window_rounds_and_clamps_utilization(self) -> None:
        window = cu._window({"utilization": 60.0, "resets_at": "2025-07-27T00:00:00Z"}, 300)
        self.assertIsNotNone(window)
        assert window is not None
        self.assertEqual(window.percentage, 60)
        self.assertEqual(window.window_minutes, 300)
        self.assertEqual(cu._window({"utilization": 150}, 300).percentage, 100)  # type: ignore[union-attr]
        self.assertIsNone(cu._window({"no": "utilization"}, 300))

    def test_fetch_usage_without_token_reports_error(self) -> None:
        self.assertEqual(cu.fetch_usage(None).error, "missing access token")

    def test_fetch_usage_parses_both_windows(self) -> None:
        payload = {
            "five_hour": {"utilization": 45.0, "resets_at": "2025-07-20T10:30:00Z"},
            "seven_day": {"utilization": 12.0, "resets_at": "2025-07-27T00:00:00Z"},
        }
        with mock.patch.object(cu, "_request_usage", return_value=payload):
            snap = cu.fetch_usage("at", plan="Max")
        self.assertIsNone(snap.error)
        self.assertEqual(snap.plan, "Max")
        assert snap.five_hour is not None and snap.seven_day is not None
        self.assertEqual(snap.five_hour.percentage, 45)
        self.assertEqual(snap.seven_day.percentage, 12)

    def test_http_error_maps_to_short_label(self) -> None:
        snap = cu.UsageSnapshot(None, None, None, None, "HTTP 401 from usage endpoint")
        self.assertEqual(cu.format_refreshed_at(snap), "ERR 401")


class WireFormatTests(unittest.TestCase):
    """Guard the exact request shapes the API rejects with a 4xx if wrong — these
    values are mocked out of every other test, so a typo would otherwise ship green."""

    @staticmethod
    def _fake_response(payload: dict):
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(payload).encode()
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_oauth_refresh_posts_form_encoded_credentials(self) -> None:
        captured: dict = {}

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            return self._fake_response({"access_token": "new", "expires_in": 3600})

        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            _, err = ca._oauth_refresh("rt-xyz")
        self.assertIsNone(err)
        req = captured["req"]
        self.assertEqual(req.full_url, ca._OAUTH_TOKEN_URL)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers.get("Content-type"), "application/x-www-form-urlencoded")
        body = req.data.decode()
        self.assertIn("grant_type=refresh_token", body)
        self.assertIn("refresh_token=rt-xyz", body)
        self.assertIn(f"client_id={ca._OAUTH_CLIENT_ID}", body)
        # Must carry a real User-Agent — the default Python-urllib UA is blocked
        # by Cloudflare (error 1010) before the request reaches the endpoint.
        ua = req.headers.get("User-agent", "")
        self.assertTrue(ua and "python-urllib" not in ua.lower(), ua)

    def test_oauth_refresh_bare_403_is_edge_block_not_revoked(self) -> None:
        # A 403 with no OAuth error body is a Cloudflare/WAF block before the
        # endpoint — transient, NOT a revoked token (which would be relogin).
        err = urllib.error.HTTPError(
            ca._OAUTH_TOKEN_URL, 403, "Forbidden", {},
            io.BytesIO(b'{"error_name":"browser_signature_banned"}'),
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=err):
            _, msg = ca._oauth_refresh("rt-xyz")
        self.assertFalse(ca._is_revoked_error(msg), msg)

    def test_oauth_refresh_403_invalid_grant_is_revoked(self) -> None:
        err = urllib.error.HTTPError(
            ca._OAUTH_TOKEN_URL, 403, "Forbidden", {},
            io.BytesIO(b'{"error":"invalid_grant"}'),
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=err):
            _, msg = ca._oauth_refresh("rt-xyz")
        self.assertTrue(ca._is_revoked_error(msg), msg)

    def test_fetch_identity_reads_the_token_owner_from_the_profile_endpoint(self) -> None:
        body = {"account": {"email": "a@example.com", "display_name": "A", "full_name": "A Full"}}
        with mock.patch.object(cu, "_request_usage", return_value=body) as req:
            self.assertEqual(ca._fetch_identity("tok"), {"email": "a@example.com", "name": "A"})
        self.assertEqual(req.call_args.kwargs["url"], ca._PROFILE_URL)
        with mock.patch.object(cu, "_request_usage", return_value="HTTP 401 from usage endpoint"):
            self.assertIsNone(ca._fetch_identity("tok"))
        self.assertIsNone(ca._fetch_identity(None))

    def test_usage_429_without_a_wait_time_shows_none(self) -> None:
        err = urllib.error.HTTPError(cu.USAGE_URL, 429, "Too Many", {"Retry-After": "0"}, io.BytesIO(b"{}"))
        with mock.patch.object(cu.urllib.request, "urlopen", side_effect=err):
            self.assertEqual(cu.format_refreshed_at(cu.fetch_usage("t")), "ERR 429")

    def test_usage_429_reports_when_the_rate_limit_clears(self) -> None:
        err = urllib.error.HTTPError(cu.USAGE_URL, 429, "Too Many", {"Retry-After": "3351"}, io.BytesIO(b"{}"))
        with mock.patch.object(urllib.request, "urlopen", side_effect=err):
            snap = cu.fetch_usage("at")
        self.assertEqual(cu.format_refreshed_at(snap), "ERR 429 · 55m")

    def test_usage_request_sends_oauth_beta_header_and_bearer(self) -> None:
        captured: dict = {}

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            return self._fake_response({"five_hour": {"utilization": 1.0}})

        with mock.patch.object(cu.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = cu._request_usage("at-xyz", timeout=5)
        self.assertIsInstance(result, dict)
        req = captured["req"]
        self.assertEqual(req.full_url, cu.USAGE_URL)
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.headers.get("Anthropic-beta"), "oauth-2025-04-20")
        self.assertEqual(req.headers.get("Authorization"), "Bearer at-xyz")


class UsageCacheTests(unittest.TestCase):
    """The usage endpoint rate-limits per token, and the timer, `list` and the
    statusline all poll it: replies are shared, and a 429 falls back to the last one."""

    NOW = 1_800_000_000
    LIMITED = "HTTP 429 from usage endpoint (retry after 1800s)"

    @staticmethod
    def _reply(used: float = 41.0) -> dict:
        return {
            "five_hour": {"utilization": 7.0, "resets_at": "2027-01-15T09:00:00Z"},  # NOW + 1h
            "seven_day": {"utilization": used, "resets_at": "2027-01-20T08:00:00Z"},
        }

    def _fetch(self, reply, *, after: int = 0, token: str = "at") -> tuple[cu.UsageSnapshot, int]:
        """(snapshot, requests sent) for one fetch at NOW + *after* seconds."""
        with (
            mock.patch.object(cu.time, "time", return_value=float(self.NOW + after)),
            mock.patch.object(cu, "_request_usage", return_value=reply) as request,
        ):
            return cu.fetch_usage(token), request.call_count

    def test_rate_limited_fetch_shows_the_last_good_reading_and_its_time(self) -> None:
        self._fetch(self._reply())
        snap, _ = self._fetch(self.LIMITED, after=600)
        assert snap.five_hour is not None and snap.seven_day is not None
        self.assertEqual((snap.five_hour.percentage, snap.seven_day.percentage), (7, 41))
        self.assertEqual(snap.refreshed_at, self.NOW)
        self.assertEqual(snap.error, self.LIMITED)  # auto-switch must not act on an old reading
        updated = cu.format_refreshed_at(snap)
        self.assertIn(cu.format_unix_time_compact(self.NOW), updated)
        self.assertIn("ERR 429 · 30m", updated)

    def test_no_request_is_sent_until_the_rate_limit_clears(self) -> None:
        self._fetch(self.LIMITED)
        snap, requests = self._fetch(self._reply(), after=600)
        self.assertEqual(requests, 0)
        self.assertEqual(snap.error, "HTTP 429 from usage endpoint (retry after 1200s)")
        snap, requests = self._fetch(self._reply(), after=1800)
        self.assertEqual((snap.error, requests), (None, 1))

    def test_a_window_that_reset_since_the_last_reading_is_unknown(self) -> None:
        self._fetch(self._reply())
        snap, _ = self._fetch(self.LIMITED, after=2 * 3600)
        self.assertIsNone(snap.five_hour)
        self.assertIsNotNone(snap.seven_day)

    def test_a_recent_reply_is_reused_then_refetched(self) -> None:
        self._fetch(self._reply())
        snap, requests = self._fetch(self._reply(50.0), after=60)
        assert snap.seven_day is not None
        self.assertEqual((snap.seven_day.percentage, snap.error, requests), (41, None, 0))
        snap, requests = self._fetch(self._reply(50.0), after=300)
        assert snap.seven_day is not None
        self.assertEqual((snap.seven_day.percentage, requests), (50, 1))

    def test_accounts_never_share_a_reading_and_no_token_is_stored(self) -> None:
        self._fetch(self._reply(), token="secret-a")
        snap, requests = self._fetch(self.LIMITED, token="secret-b")
        self.assertEqual((snap.seven_day, requests), (None, 1))
        self.assertNotIn("secret-", cu._cache_path().read_text(encoding="utf-8"))

    def test_an_unusable_cache_still_fetches(self) -> None:
        path = cu._cache_path()
        path.parent.mkdir(parents=True)
        for junk in ("not json", json.dumps({cu._cache_key("at"): {"fetched_at": "x", "reply": 3}})):
            path.write_text(junk, encoding="utf-8")
            snap, requests = self._fetch(self._reply())
            self.assertEqual((snap.error, requests), (None, 1))
        with mock.patch.object(cu.u, "file_lock", side_effect=PermissionError):
            snap, _ = self._fetch(self._reply(), after=600)
        self.assertIsNone(snap.error)

    def test_a_rotated_token_of_the_same_account_keeps_its_last_reading(self) -> None:
        with mock.patch.object(cu.time, "time", return_value=float(self.NOW)):
            with mock.patch.object(cu, "_request_usage", return_value=self._reply()):
                cu.fetch_usage("old-token", account="acct-a/org")
            with (
                mock.patch.object(cu, "_request_usage", return_value=self.LIMITED),
                mock.patch.object(cu, "_CACHE_TTL_SEC", 0),
            ):
                snap = cu.fetch_usage("new-token", account="acct-a/org")
        assert snap.seven_day is not None
        self.assertEqual((snap.seven_day.percentage, snap.error), (41, self.LIMITED))


class LiveUsageTests(unittest.TestCase):
    """Claude Code's own 5h/7d numbers (saved by the statusline) fill in while the endpoint
    answers 429, and only ever on the account they belong to."""

    NOW = 1_800_000_000
    MINE = NOW + 5 * 86400  # 7d resets, one per account
    OTHER = NOW + 86400
    LIMITED = cu.UsageSnapshot(None, None, "Pro", None, "HTTP 429 from usage endpoint (retry after 1800s)")

    def setUp(self) -> None:
        clock = mock.patch.object(cu.time, "time", return_value=float(self.NOW))
        clock.start()
        self.addCleanup(clock.stop)

    def _live(self, *entries: tuple[int, int, int]) -> None:
        """Save (7d reset, 5h %, seconds ago) readings the way the statusline does."""
        path = cu._live_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    str(reset): {
                        "seen_at": self.NOW - ago,
                        "five_hour": {"used_percentage": used, "resets_at": self.NOW + 3600},
                        "seven_day": {"used_percentage": 47, "resets_at": reset},
                    }
                    for reset, used, ago in entries
                }
            ),
            encoding="utf-8",
        )

    def _known(self, account: str, reset: int) -> None:
        """A successful endpoint reply that ties *account* to its 7d window."""
        at = datetime.fromtimestamp(reset, timezone.utc).isoformat()
        reply = {"five_hour": None, "seven_day": {"utilization": 79.0, "resets_at": at}}
        with mock.patch.object(cu, "_request_usage", return_value=reply):
            cu.fetch_usage("token-" + account, account=account)

    def _used(self, snapshot: cu.UsageSnapshot) -> int | None:
        return snapshot.five_hour.percentage if snapshot.five_hour else None

    def test_the_only_unknown_account_gets_the_live_numbers(self) -> None:
        self._known("b/org", self.OTHER)
        self._live((self.OTHER, 90, 10), (self.MINE, 48, 60))
        snap = cu.with_live_windows(self.LIMITED, "a/org", others=["b/org"], active=True)
        assert snap.seven_day is not None
        self.assertEqual((self._used(snap), snap.seven_day.percentage), (48, 47))
        self.assertEqual(snap.seven_day.reset_time, self.MINE)
        self.assertEqual(snap.refreshed_at, self.NOW - 60)
        self.assertEqual(snap.error, self.LIMITED.error)

    def test_a_known_window_matches_even_when_the_account_is_parked(self) -> None:
        self._known("a/org", self.MINE)
        self._live((self.MINE + 1, 48, 60))
        snap = cu.with_live_windows(self.LIMITED, "a/org", others=["b/org"], active=False)
        self.assertEqual(self._used(snap), 48)

    def test_numbers_that_may_belong_to_another_account_are_not_shown(self) -> None:
        self._live((self.MINE, 48, 60))
        for others, active in ((["b/org"], True), ([None], True), ([], False)):  # b's window is unknown
            snap = cu.with_live_windows(self.LIMITED, "a/org", others=others, active=active)
            self.assertIsNone(self._used(snap), (others, active))
        self._known("b/org", self.MINE)
        snap = cu.with_live_windows(self.LIMITED, "a/org", others=["b/org"], active=True)
        self.assertIsNone(self._used(snap))
        self.assertIs(cu.with_live_windows(self.LIMITED, None, others=[], active=True), self.LIMITED)

    def test_only_newer_numbers_replace_a_reading(self) -> None:
        self._known("a/org", self.MINE)
        self._live((self.MINE, 48, 60))
        fetched = cu.UsageSnapshot(cu.UsageWindow(50, self.NOW + 3600, 300), None, "Pro", self.NOW, None)
        self.assertIs(cu.with_live_windows(fetched, "a/org", others=[], active=True), fetched)

    def test_a_five_hour_window_that_ended_is_unknown(self) -> None:
        self._live((self.MINE, 48, 7200))
        with mock.patch.object(cu.time, "time", return_value=float(self.NOW + 3601)):
            snap = cu.with_live_windows(self.LIMITED, "a/org", others=[], active=True)
        self.assertIsNone(snap.five_hour)
        self.assertIsNotNone(snap.seven_day)

    def test_a_broken_file_changes_nothing(self) -> None:
        path = cu._live_path()
        path.parent.mkdir(parents=True)
        for junk in ("nope", "[]", '{"x": 1}', json.dumps({str(self.MINE): {"seen_at": "x", "seven_day": 3}})):
            path.write_text(junk, encoding="utf-8")
            snap = cu.with_live_windows(self.LIMITED, "a/org", others=[], active=True)
            self.assertIs(snap, self.LIMITED, junk)


class _HomeMixin(unittest.TestCase):
    home: Path = Path()
    keychain: str | None = None

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "claude"
        (self.home / "accounts").mkdir(parents=True)
        env = mock.patch.dict(
            os.environ,
            {
                "CLAUDE_CONFIG_DIR": str(self.home),
                "CLAUDE_ACCOUNT_DIR": str(self.home / "accounts"),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_CREDENTIALS_JSON", None)

        self.keychain = None
        acct = mock.patch.object(ca, "_keychain_account", return_value="tester")
        read = mock.patch.object(ca, "_read_keychain_creds", side_effect=lambda: self.keychain)
        write = mock.patch.object(ca, "_write_keychain_creds", side_effect=self._write_keychain)
        # The token-owner API lookup is offline by default; tests set this.
        self.api_identity = None
        api = mock.patch.object(ca, "_fetch_identity", side_effect=lambda _t: self.api_identity)
        for patch in (acct, read, write, api):
            patch.start()
            self.addCleanup(patch.stop)

    def _write_keychain(self, content: str) -> bool:
        self.keychain = content
        return True

    def set_active(self, oauth: dict, *, mcp: bool = True) -> None:
        env: dict = {"claudeAiOauth": dict(oauth)}
        if mcp:
            env["mcpOAuth"] = {"srv": {"token": "keep-me"}}
        text = json.dumps(env)
        self.keychain = text
        ca._creds_file().write_text(text, encoding="utf-8")

    def active_oauth(self) -> dict | None:
        return ca._read_active_oauth()

    def write_profile(self, name: str, oauth: dict) -> Path:
        path = self.home / "accounts" / f"{name}.json"
        path.write_text(json.dumps(oauth), encoding="utf-8")
        return path

    def mark_current(self, name: str) -> None:
        (self.home / "accounts" / ".current-profile").write_text(name, encoding="utf-8")

    def quiet(self, function, *args) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return function(*args)

    def capture(self, function, *args, **kwargs) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = function(*args, **kwargs)
        return result, out.getvalue(), err.getvalue()


class ProfileCommandTests(_HomeMixin):
    def test_switch_picker_shows_identity_and_full_plan(self) -> None:
        self.write_profile("personal", _oauth(sub="pro", tier="default_claude_pro"))
        self.write_profile("work", {
            "claudeAiOauth": _oauth(sub="team", tier="default_claude_max_5x"),
            "aiAccountsAccount": {"name": "Test User", "email": "user@example.com"},
        })
        with mock.patch("builtins.input", return_value="2"), mock.patch.object(
            ca, "cmd_switch", return_value=0
        ) as switch:
            rc, out, _ = self.capture(ca.cmd_switch_interactive)
        plain = ca._ANSI_RE.sub("", out)
        self.assertEqual(rc, 0)
        self.assertRegex(plain, r"1\) personal\s+—\s+Pro")
        self.assertRegex(plain, r"2\) work\s+Test User <user@example.com>\s+Team · 5x")
        switch.assert_called_once_with("work")

    def test_save_captures_only_the_oauth_blob(self) -> None:
        self.set_active(_oauth(access="live", refresh="rt-live"))
        self.assertEqual(self.quiet(ca.cmd_save, "work"), 0)
        profile_file = self.home / "accounts" / "work.json"
        container = json.loads(profile_file.read_text())
        self.assertNotIn("mcpOAuth", container)  # profile is account-only
        # Tokens live in the OS credential store now — only the marker + the
        # non-secret oauth fields (expiresAt etc.) stay in the file.
        self.assertNotIn("refreshToken", container["claudeAiOauth"])
        self.assertNotIn("accessToken", container["claudeAiOauth"])
        self.assertIn(ps.SECRETS_KEY, container)
        oauth = ca._read_profile_oauth(profile_file)
        assert oauth is not None
        self.assertEqual(oauth["refreshToken"], "rt-live")
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(), "work")

    def test_save_without_credentials_errors(self) -> None:
        self.assertEqual(self.quiet(ca.cmd_save, "work"), 1)

    def test_save_never_writes_stale_file_creds_over_the_live_keychain(self) -> None:
        # Claude Code rotates tokens in the keychain only, so the file goes stale.
        # A keychain read that misses once makes save fall back to that file; it
        # must not then push the stale (rotated-away) token into the keychain.
        self.set_active(_oauth(access="at-live", refresh="rt-live"))
        live = self.keychain
        ca._creds_file().write_text(
            json.dumps({"claudeAiOauth": _oauth(access="at-stale", refresh="rt-stale")}),
            encoding="utf-8",
        )
        reads = iter([None])
        with mock.patch.object(
            ca, "_read_keychain_creds", side_effect=lambda: next(reads, self.keychain)
        ):
            self.assertEqual(self.quiet(ca.cmd_save, "work"), 0)
        self.assertEqual(self.keychain, live)

    def test_switch_activates_profile_and_preserves_mcp_tokens(self) -> None:
        self.set_active(_oauth(access="at-a", refresh="rt-a"))
        # Far-future expiry so the switch's in-place refresh doesn't fire — this
        # test is about mcp-token preservation, not token refresh.
        self.write_profile("work", _oauth(access="at-w", refresh="rt-w", expires_in_ms=30 * 24 * 3600 * 1000))
        self.assertEqual(self.quiet(ca.cmd_switch, "work"), 0)
        active = self.active_oauth()
        assert active is not None
        self.assertEqual(active["refreshToken"], "rt-w")
        # mcpOAuth in both stores survives the account swap.
        self.assertEqual(json.loads(self.keychain or "{}")["mcpOAuth"]["srv"]["token"], "keep-me")
        self.assertEqual(json.loads(ca._creds_file().read_text())["mcpOAuth"]["srv"]["token"], "keep-me")
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(), "work")

    def test_switch_folds_rotated_outgoing_token_into_profile(self) -> None:
        self.write_profile("old", _oauth(access="at-old", refresh="rt-old"))
        self.write_profile(
            "new",
            _oauth(
                access="at-new",
                refresh="rt-new",
                expires_in_ms=30 * 24 * 3600 * 1000,
            ),
        )
        # Same refresh token (the match key) but a rotated access token.
        self.set_active(_oauth(access="at-rotated", refresh="rt-old"))
        self.mark_current("old")
        self.quiet(ca.cmd_switch, "new")
        old = ca._read_profile_oauth(self.home / "accounts" / "old.json")
        assert old is not None
        self.assertEqual(old["accessToken"], "at-rotated")

    def test_switch_refreshes_expiring_account_before_changing_live_login(self) -> None:
        original = _oauth(access="old-access", refresh="old-refresh")
        self.set_active(original)
        self.write_profile("old", original)
        self.mark_current("old")
        target = self.write_profile("new", _oauth(access="stale", refresh="new-refresh", expires_in_ms=-1000))
        observed: list[str] = []

        def refresh(token: str):
            observed.append(token)
            self.assertEqual(self.active_oauth()["refreshToken"], "old-refresh")
            self.assertEqual(ca._marked_profile().stem, "old")
            return {"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}, None

        with mock.patch.object(ca, "_oauth_refresh", side_effect=refresh):
            self.assertEqual(self.quiet(ca.cmd_switch, "new"), 0)

        self.assertEqual(observed, ["new-refresh"])
        self.assertEqual(self.active_oauth()["refreshToken"], "rotated")
        self.assertEqual(ca._read_profile_oauth(target)["refreshToken"], "rotated")
        self.assertEqual(ca._marked_profile().stem, "new")

    def test_switch_refresh_failure_leaves_original_login_and_marker_untouched(self) -> None:
        original = _oauth(access="old-access", refresh="old-refresh")
        self.set_active(original)
        self.write_profile("old", original)
        self.mark_current("old")
        self.write_profile("new", _oauth(access="stale", refresh="new-refresh", expires_in_ms=-1000))

        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "temporary outage")):
            self.assertEqual(self.quiet(ca.cmd_switch, "new"), 1)

        self.assertEqual(self.active_oauth()["refreshToken"], "old-refresh")
        self.assertEqual(ca._marked_profile().stem, "old")
        self.assertEqual(json.loads(self.keychain)["claudeAiOauth"]["refreshToken"], "old-refresh")

    def test_switch_revoked_target_never_replaces_a_working_login(self) -> None:
        original = _oauth(access="old-access", refresh="old-refresh")
        self.set_active(original)
        self.write_profile("old", original)
        self.mark_current("old")
        self.write_profile("new", _oauth(access="expired", refresh="revoked", expires_in_ms=-1000))

        with (
            mock.patch.object(ca, "_oauth_refresh", return_value=(None, "revoked: invalid_grant")),
            mock.patch.object(ca, "cmd_login_switch") as login,
        ):
            self.assertEqual(self.quiet(ca.cmd_switch, "new"), 1)
        login.assert_not_called()
        self.assertEqual(self.active_oauth()["refreshToken"], "old-refresh")
        self.assertEqual(ca._marked_profile().stem, "old")

    def test_switch_keychain_write_failure_keeps_previous_account_active(self) -> None:
        original = _oauth(access="old-access", refresh="old-refresh")
        self.set_active(original)
        self.write_profile("old", original)
        self.mark_current("old")
        self.write_profile("new", _oauth(access="new-access", refresh="new-refresh", expires_in_ms=30 * 86400 * 1000))
        before_file = ca._creds_file().read_text(encoding="utf-8")

        with mock.patch.object(ca, "_write_keychain_creds", return_value=False):
            self.assertEqual(self.quiet(ca.cmd_switch, "new"), 1)

        self.assertEqual(self.keychain, before_file)
        self.assertEqual(ca._creds_file().read_text(encoding="utf-8"), before_file)
        self.assertEqual(ca._marked_profile().stem, "old")

    def test_switch_missing_profile_errors(self) -> None:
        self.assertEqual(self.quiet(ca.cmd_switch, "ghost"), 1)

    def test_list_shows_usage_and_active_marker(self) -> None:
        oauth = _oauth(access="at-a", refresh="rt-a")
        self.write_profile("active", oauth)
        self.set_active(oauth)
        self.mark_current("active")
        snap = cu.UsageSnapshot(
            cu.UsageWindow(45, 2_000_000_000, 300),
            cu.UsageWindow(12, 2_000_000_000, 10080),
            "Max",
            2_000_000_000,
            None,
        )
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            result, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertIn("PLAN", text)
        self.assertIn("Max", text)
        self.assertIn("5H USED", text)
        self.assertIn("1W USED", text)
        self.assertEqual(text.count("ACTIVE"), 1)

    def test_list_shows_live_numbers_while_the_active_account_is_rate_limited(self) -> None:
        now = int(time.time())
        ids = {"accountUuid": "uuid-a", "organizationUuid": "org"}
        active = {**_oauth(access="at-a", refresh="rt-a"), **ids}
        self.write_profile("a", active)
        self.set_active(active)
        self.mark_current("a")
        self.write_profile("b", {**_oauth(access="at-b", refresh="rt-b"), **ids, "accountUuid": "uuid-b"})
        week = datetime.fromtimestamp(now + 86400, timezone.utc).isoformat()
        cu._live_path().parent.mkdir(parents=True, exist_ok=True)
        cu._live_path().write_text(
            json.dumps(
                {
                    str(now + 5 * 86400): {
                        "seen_at": now,
                        "five_hour": {"used_percentage": 48, "resets_at": now + 3600},
                        "seven_day": {"used_percentage": 47, "resets_at": now + 5 * 86400},
                    }
                }
            ),
            encoding="utf-8",
        )

        def request(token, **_kwargs):
            if token == "at-a":
                return "HTTP 429 from usage endpoint (retry after 1800s)"
            return {"seven_day": {"utilization": 79.0, "resets_at": week}}

        with (
            mock.patch.object(cu, "_request_usage", side_effect=request),
            mock.patch.object(ca, "_print_accounts_table") as table,
        ):
            self.quiet(ca.cmd_list)  # fills b's window; a and b are fetched in parallel
            self.quiet(lambda: ca.cmd_list(only_active=True))
        row = table.call_args.args[0][0]
        self.assertIn("48%", row["usage_5h"])
        self.assertIn("47%", row["usage_1week"])

    def test_autoswitch_and_list_share_one_reading_per_account(self) -> None:
        oauth = {**_oauth(access="at-a", refresh="rt-a"), "accountUuid": "uuid-a", "organizationUuid": "org"}
        self.write_profile("a", oauth)
        reply = {"seven_day": {"utilization": 12.0, "resets_at": "2099-01-01T00:00:00Z"}}
        with mock.patch.object(cu, "_request_usage", return_value=reply) as request:
            ca._autoswitch_probe("a", {**oauth, "accessToken": "rotated"})
            self.quiet(ca.cmd_list)
        self.assertEqual(request.call_count, 1)

    def _active_profile_with_email(self, saved: dict, live: dict) -> None:
        (self.home / "accounts" / "active.json").write_text(
            json.dumps({"claudeAiOauth": saved, "aiAccountsAccount": {"email": "user@example.com"}}),
            encoding="utf-8",
        )
        self.set_active(live)
        self.mark_current("active")

    def test_list_keeps_the_last_reading_when_the_active_account_is_rate_limited(self) -> None:
        oauth = _oauth(access="at-a", refresh="rt-a")
        self._active_profile_with_email(oauth, oauth)
        now = int(time.time())
        good = cu.UsageSnapshot(
            cu.UsageWindow(45, now + 3600, 300), cu.UsageWindow(98, now + 86400, 10080), "Max", now, None
        )
        limited = cu.UsageSnapshot(None, None, "Max", None, "HTTP 429 from usage endpoint")
        with mock.patch.object(cu, "fetch_usage", side_effect=[good, limited, limited]):
            self.capture(ca.cmd_list, json_output=True)  # what the timer runs also feeds the table
            _, output, _ = self.capture(ca.cmd_list)
            _, as_json, _ = self.capture(ca.cmd_list, json_output=True)
        row = next(line for line in ca._ANSI_RE.sub("", output).splitlines() if " active " in line)
        self.assertIn("45%", row)
        self.assertIn("98%", row)
        self.assertIn(f"{datetime.fromtimestamp(now):%H:%M}", output)
        self.assertIn("ERR 429", output)
        # --json stays live-only: quota-reset detection must not take an old reading for a new one.
        self.assertIsNone(json.loads(as_json)[0]["usage"]["weekly"])

    def test_list_queries_the_active_account_with_the_live_token(self) -> None:
        # Claude Code rotates the live token by itself, so the saved copy goes dead.
        self._active_profile_with_email(
            _oauth(access="at-saved", refresh="rt-saved"), _oauth(access="at-live", refresh="rt-live")
        )
        ca._config_json().write_text(
            json.dumps({"oauthAccount": {"emailAddress": "user@example.com"}}), encoding="utf-8"
        )
        empty = cu.UsageSnapshot(None, None, None, None, None)
        with mock.patch.object(cu, "fetch_usage", return_value=empty) as fetch:
            self.capture(ca.cmd_list)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ["at-live"])

    def test_list_marks_other_profile_of_the_active_account_same_acct(self) -> None:
        oauth = _oauth(access="at-a", refresh="rt-a")
        for name, profile_oauth in (("again", _oauth(access="at-b", refresh="rt-b")), ("active", oauth)):
            path = self.home / "accounts" / f"{name}.json"
            path.write_text(
                json.dumps({"claudeAiOauth": profile_oauth, "aiAccountsAccount": {"email": "user@example.com"}}),
                encoding="utf-8",
            )
        self.set_active(oauth)
        self.mark_current("active")
        snap = cu.UsageSnapshot(None, None, None, None, None)
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            result, output, _ = self.capture(ca.cmd_list)
        lines = ca._ANSI_RE.sub("", output).splitlines()
        self.assertEqual(result, 0)
        self.assertIn("ACTIVE", next(line for line in lines if " active " in line))
        self.assertIn("SAME ACCT", next(line for line in lines if " again " in line))

    def test_list_fetches_concurrently_without_swapping_rows(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        self.write_profile("b", _oauth(access="at-b", refresh="rt-b"))
        both_started = threading.Barrier(2)

        def fetch(token, **kwargs):
            both_started.wait(timeout=2)
            return cu.UsageSnapshot(
                cu.UsageWindow(12 if token == "at-a" else 73, 2_000_000_000, 300),
                None, None, 2_000_000_000, None,
            )

        with mock.patch.object(cu, "fetch_usage", side_effect=fetch), mock.patch.object(
            ca, "_print_accounts_table"
        ) as table:
            self.assertEqual(self.quiet(ca.cmd_list), 0)
        rows = table.call_args.args[0]
        self.assertEqual([row["profile"] for row in rows], ["a", "b"])
        self.assertIn("12%", rows[0]["usage_5h"])
        self.assertIn("73%", rows[1]["usage_5h"])

    def test_list_hides_usage_columns_when_all_empty(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        empty = cu.UsageSnapshot(None, None, None, None, "HTTP 401 from usage endpoint")
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=empty):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertNotIn("5H USED", text)
        self.assertNotIn("1W USED", text)
        self.assertNotIn("FABLE 1W", text)

    def test_list_shows_fable_weekly_column(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        snap = cu.UsageSnapshot(
            None, cu.UsageWindow(59, 2_000_000_000, 10080), None, 2_000_000_000, None,
            fable_seven_day=cu.UsageWindow(80, 2_000_000_000, 10080),
        )
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertIn("FABLE 1W", text)
        self.assertIn("80%", text)

    def _voucher_snapshot(self, vouchers: cu.ResetVouchers) -> cu.UsageSnapshot:
        return cu.UsageSnapshot(
            cu.UsageWindow(45, 2_000_000_000, 300), None, "Max", 2_000_000_000, None, vouchers
        )

    def test_list_shows_reset_voucher_count_and_expiry_columns(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        soon = int(time.time()) + 11 * 86_400 + 4 * 3600 + 600
        snap = self._voucher_snapshot(cu.ResetVouchers(1, (soon,)))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertIn("RESETS LEFT", text)
        self.assertIn("RESETS EXPIRE", text)
        self.assertIn("│ 1           │ 11d 4h        │", text)

    def test_reset_counts_are_right_aligned_in_the_resets_column(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        self.write_profile("b", _oauth(access="at-b", refresh="rt-b"))
        counts = {"at-a": 3, "at-b": 12}
        with mock.patch.object(
            ca.claude_usage,
            "fetch_usage",
            side_effect=lambda token, **_: self._voucher_snapshot(cu.ResetVouchers(counts[token])),
        ):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertIn("│  3          │", text)
        self.assertIn("│ 12          │", text)

    def test_list_hides_reset_columns_when_count_unknown(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        snap = self._voucher_snapshot(cu.ResetVouchers())
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertNotIn("RESETS LEFT", text)
        self.assertNotIn("RESETS EXPIRE", text)

    def test_zero_vouchers_render_zero_not_dash(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        snap = self._voucher_snapshot(cu.ResetVouchers(0))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap), mock.patch.object(
            ca, "_print_accounts_table"
        ) as table:
            self.quiet(ca.cmd_list)
        row = table.call_args.args[0][0]
        self.assertEqual(ca._ANSI_RE.sub("", row["resets"]), "0")
        self.assertEqual(ca._ANSI_RE.sub("", row["reset_expiry"]), "—")

    def test_json_carries_reset_vouchers_per_profile(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        soon = int(time.time()) + 3 * 86_400
        snap = self._voucher_snapshot(cu.ResetVouchers(1, (soon,)))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(lambda: ca.cmd_list(json_output=True))
        vouchers = json.loads(output)[0]["reset_vouchers"]
        self.assertEqual(vouchers["count"], 1)
        self.assertEqual(vouchers["vouchers"][0]["expires_at_unix"], soon)

    def _credits_snapshot(self, credits: cu.ExtraUsage | None) -> cu.UsageSnapshot:
        return cu.UsageSnapshot(
            cu.UsageWindow(45, 2_000_000_000, 300), None, "Max", 2_000_000_000, None, credits=credits
        )

    def test_list_shows_credits_column(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        snap = self._credits_snapshot(cu.ExtraUsage(6626, 10000, 2, "USD", 66))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertIn("CREDITS", text)
        self.assertIn("66% · $66.26 / $100.00 │", text)
        self.assertIn("│ resets ", text)

    def test_list_hides_credits_column_when_unknown(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=self._credits_snapshot(None)):
            _, output, _ = self.capture(ca.cmd_list)
        self.assertNotIn("CREDITS", ca._ANSI_RE.sub("", output))

    def test_json_carries_credits_per_profile(self) -> None:
        self.write_profile("a", _oauth(access="at-a", refresh="rt-a"))
        snap = self._credits_snapshot(cu.ExtraUsage(6626, 10000, 2, "USD", 66))
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            _, output, _ = self.capture(lambda: ca.cmd_list(json_output=True))
        credits = json.loads(output)[0]["credits"]
        self.assertEqual((credits["used"], credits["limit"], credits["percent"]), (66.26, 100.0, 66))

    def test_list_shows_account_from_stored_identity(self) -> None:
        path = self.home / "accounts" / "work.json"
        path.write_text(
            json.dumps(
                {
                    "claudeAiOauth": _oauth(access="at-a", refresh="rt-a"),
                    "aiAccountsAccount": {"email": "ai-accounts@example.com", "name": "ai-accounts"},
                }
            ),
            encoding="utf-8",
        )
        empty = cu.UsageSnapshot(None, None, None, None, "HTTP 401")
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=empty):
            _, output, _ = self.capture(ca.cmd_list)
        text = ca._ANSI_RE.sub("", output)
        self.assertIn("ACCOUNT", text)
        self.assertIn("ai-accounts <ai-accounts@example.com>", text)

    def test_usage_shows_only_active_profile(self) -> None:
        active = _oauth(access="at-a", refresh="rt-a")
        self.write_profile("active", active)
        self.write_profile("other", _oauth(access="at-b", refresh="rt-b"))
        self.set_active(active)
        self.mark_current("active")
        snap = cu.UsageSnapshot(
            cu.UsageWindow(45, 2_000_000_000, 300),
            cu.UsageWindow(12, 2_000_000_000, 10080),
            "Max",
            2_000_000_000,
            None,
        )
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap) as fetch:
            result, output, _ = self.capture(lambda: ca.cmd_list(only_active=True))
        text = ca._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertEqual(fetch.call_count, 1)  # only the active account is queried
        self.assertIn("Current Claude account", text)
        self.assertEqual(text.count("ACTIVE"), 1)
        self.assertNotIn("other", text)

    def test_usage_reports_when_no_active_profile(self) -> None:
        self.write_profile("saved", _oauth(access="at-a", refresh="rt-a"))
        result, output, err = self.capture(lambda: ca.cmd_list(only_active=True))
        text = ca._ANSI_RE.sub("", output + err)
        self.assertEqual(result, 0)
        self.assertNotIn("PROFILE", text)  # no table rendered
        self.assertIn("No active Claude account", text)

    def test_list_json_round_trips_profile_and_usage(self) -> None:
        oauth = _oauth(access="at-a", refresh="rt-a")
        self.write_profile("active", oauth)
        self.set_active(oauth)
        self.mark_current("active")
        snap = cu.UsageSnapshot(
            cu.UsageWindow(45, 2_000_000_000, 300),
            cu.UsageWindow(12, 2_000_000_000, 10080),
            "Max",
            2_000_000_000,
            None,
        )
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=snap):
            result, output, _ = self.capture(lambda: ca.main(["list", "--json"]))
        self.assertEqual(result, 0)
        self.assertNotIn("\033[", output)  # no ANSI in --json output
        entries = json.loads(output)
        self.assertEqual(
            entries,
            [
                {
                    "name": "active",
                    "active": True,
                    "usage": {
                        "hourly": {
                            "percent": 45,
                            "remaining_percent": 55,
                            "reset_time": 2_000_000_000,
                            "window_minutes": 300,
                        },
                        "weekly": {
                            "percent": 12,
                            "remaining_percent": 88,
                            "reset_time": 2_000_000_000,
                            "window_minutes": 10080,
                        },
                        "refreshed_at": 2_000_000_000,
                        "error": None,
                    },
                    "no_quota_api": False,
                    "reset_vouchers": {"count": None, "expires_soonest": None, "vouchers": []},
                    "credits": None,
                    # Tier included, so a 5x-to-20x change on the same plan is
                    # still visible to quota-reset detection.
                    "plan": "Max · 20x",
                }
            ],
        )

    def test_usage_json_empty_array_when_no_active_profile(self) -> None:
        self.write_profile("saved", _oauth(access="at-a", refresh="rt-a"))
        result, output, _err = self.capture(lambda: ca.main(["usage", "--json"]))
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output), [])

    def test_save_snapshots_identity_from_config_json(self) -> None:
        self.set_active(_oauth(access="live", refresh="rt-live"))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "a@b.co", "displayName": "AB"}}),
            encoding="utf-8",
        )
        self.assertEqual(self.quiet(ca.cmd_save, "work"), 0)
        stored = ca._read_profile_identity(self.home / "accounts" / "work.json")
        self.assertEqual(stored, {"email": "a@b.co", "name": "AB"})

    def test_remove_current_profile_clears_marker(self) -> None:
        self.write_profile("work", _oauth())
        self.mark_current("work")
        self.assertEqual(self.quiet(ca.cmd_remove, "work"), 0)
        self.assertFalse((self.home / "accounts" / ".current-profile").exists())

    def test_sync_writes_rotated_active_back_to_profile(self) -> None:
        profile = self.write_profile("work", _oauth(access="at-old", refresh="rt-1"))
        self.set_active(_oauth(access="at-live", refresh="rt-1"))
        self.mark_current("work")
        self.assertEqual(self.quiet(ca.cmd_sync), 0)
        self.assertEqual(ca._read_profile_oauth(profile)["accessToken"], "at-live")

    def test_save_no_args_derives_name_from_active_email(self) -> None:
        self.set_active(_oauth(access="live", refresh="rt-live"))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "user@example.com", "displayName": "User"}}),
            encoding="utf-8",
        )
        self.assertEqual(self.quiet(ca.cmd_save), 0)
        self.assertTrue((self.home / "accounts" / "user.json").is_file())
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(), "user")

    def test_save_no_args_names_profile_from_token_owner_not_stale_config(self) -> None:
        # After `switch`, ~/.claude.json still names the previous account until
        # Claude Code relaunches; the token's real owner comes from the API.
        old = self.write_profile("old", _oauth(access="at-old", refresh="rt-old"))
        before = old.read_text(encoding="utf-8")
        self.set_active(_oauth(access="live", refresh="rt-live"))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "old@example.com", "displayName": "Old"}}),
            encoding="utf-8",
        )
        self.api_identity = {"email": "new@example.com", "name": "New"}
        self.assertEqual(self.quiet(ca.cmd_save), 0)
        self.assertEqual(old.read_text(encoding="utf-8"), before)
        new = self.home / "accounts" / "new.json"
        self.assertEqual(ca._read_profile_oauth(new)["accessToken"], "live")
        self.assertEqual(ca._read_profile_identity(new), {"email": "new@example.com", "name": "New"})

    def test_save_no_args_refuses_to_overwrite_another_token_when_owner_unverified(self) -> None:
        old = self.write_profile("old", _oauth(access="at-old", refresh="rt-old"))
        before = old.read_text(encoding="utf-8")
        self.set_active(_oauth(access="live", refresh="rt-live"))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "old@example.com"}}), encoding="utf-8"
        )
        result, _out, err = self.capture(ca.cmd_save)
        self.assertEqual(result, 1)
        self.assertIn("pass a name explicitly", err)
        self.assertEqual(old.read_text(encoding="utf-8"), before)

    def test_save_no_args_without_email_fails_with_no_profile_created(self) -> None:
        self.set_active(_oauth(access="live", refresh="rt-live"))
        # No ~/.claude.json identity at all — no email to derive a name from.
        result, _out, err = self.capture(ca.cmd_save)
        self.assertEqual(result, 1)
        self.assertIn("Could not derive a name", err)
        self.assertIn("pass a name explicitly", err)
        self.assertEqual(list((self.home / "accounts").glob("*.json")), [])

    def test_remove_interactive_picker_removes_selected_profile(self) -> None:
        self.write_profile("work", _oauth())
        self.write_profile("personal", _oauth())
        # Profiles are sorted alphabetically ("personal", "work"), so "1" is personal.
        with mock.patch("builtins.input", return_value="1"):
            result, output, _err = self.capture(ca.cmd_remove_interactive)
        text = ca._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertIn("work", text)
        self.assertIn("personal", text)
        self.assertFalse((self.home / "accounts" / "personal.json").exists())
        self.assertTrue((self.home / "accounts" / "work.json").exists())

    def test_remove_interactive_with_no_saved_profiles(self) -> None:
        result, _out, err = self.capture(ca.cmd_remove_interactive)
        self.assertEqual(result, 1)
        self.assertIn("No saved Claude profiles", err)

    def test_help_alias_prints_help(self) -> None:
        result, output, _err = self.capture(lambda: ca.main(["help"]))
        self.assertEqual(result, 0)
        self.assertIn("USAGE", output)


class ProfileSecretsTests(_HomeMixin):
    """claude_accounts' adoption of the shared OS-credential-store helper."""

    @pytest.fixture(autouse=True)
    def _inject_profile_store(self, profile_store):
        self.store = profile_store

    def _write_legacy_profile(self, name: str, oauth: dict, identity: dict | None = None) -> Path:
        """A pre-migration plaintext profile: tokens still inline, no `_secrets` marker."""
        path = self.home / "accounts" / f"{name}.json"
        payload: dict = {"claudeAiOauth": oauth}
        if identity:
            payload["aiAccountsAccount"] = identity
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _write_bare_legacy_profile(self, name: str, oauth: dict) -> Path:
        """A profile from before 2026-07-20: the bare oauth blob at the top
        level, not wrapped in claudeAiOauth."""
        path = self.home / "accounts" / f"{name}.json"
        path.write_text(json.dumps(oauth), encoding="utf-8")
        return path

    def test_legacy_profile_migrates_tokens_into_the_store_on_first_read(self) -> None:
        path = self._write_legacy_profile("work", _oauth(access="at-legacy", refresh="rt-legacy"))
        oauth = self.quiet(ca._read_profile_oauth, path)
        assert oauth is not None
        self.assertEqual(oauth["refreshToken"], "rt-legacy")

        container = json.loads(path.read_text())
        self.assertNotIn("refreshToken", container["claudeAiOauth"])
        self.assertNotIn("accessToken", container["claudeAiOauth"])
        # Non-secret fields stay in the file.
        self.assertIn("expiresAt", container["claudeAiOauth"])
        marker = container[ps.SECRETS_KEY]
        self.assertTrue(marker["has_refresh_token"])
        self.assertEqual(marker["fingerprint"], ps.fingerprint("rt-legacy"))
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        # The tokens actually landed in the (fake) store.
        secret_key = marker["key"]
        self.assertIn(secret_key, self.store.slots)

        # Second run: no-op — same result, file unchanged, no duplicate migration.
        before = path.read_bytes()
        oauth_again = self.quiet(ca._read_profile_oauth, path)
        self.assertEqual(oauth_again, oauth)
        self.assertEqual(path.read_bytes(), before)

    def test_bare_shape_legacy_profile_is_rewrapped_and_migrated_on_first_read(self) -> None:
        path = self._write_bare_legacy_profile("work", _oauth(access="at-legacy", refresh="rt-legacy"))
        oauth = self.quiet(ca._read_profile_oauth, path)
        assert oauth is not None
        self.assertEqual(oauth["refreshToken"], "rt-legacy")

        container = json.loads(path.read_text())
        self.assertIn("claudeAiOauth", container)  # rewrapped, not left bare
        self.assertNotIn("refreshToken", container["claudeAiOauth"])
        self.assertNotIn("accessToken", container["claudeAiOauth"])
        marker = container[ps.SECRETS_KEY]
        self.assertTrue(marker["has_refresh_token"])
        self.assertIn(marker["key"], self.store.slots)

    def test_bare_shape_profile_in_a_readonly_dir_still_reads(self) -> None:
        if os.name != "posix":
            self.skipTest("chmod-based read-only dir is POSIX-only")
        path = self._write_bare_legacy_profile("work", _oauth(access="at-ro", refresh="rt-ro"))
        path.parent.chmod(0o500)
        try:
            oauth = self.quiet(ca._read_profile_oauth, path)
        finally:
            path.parent.chmod(0o700)
        assert oauth is not None
        self.assertEqual(oauth["refreshToken"], "rt-ro")  # rewrap failed silently; bare data still returned

    def test_unavailable_store_leaves_the_legacy_file_untouched_with_one_warning(self) -> None:
        path = self._write_legacy_profile("work", _oauth(access="at-legacy", refresh="rt-legacy"))
        before = path.read_bytes()
        self.store.unavailable = True

        _rc, _out, err = self.capture(ca._read_profile_oauth, path)
        self.assertEqual(path.read_bytes(), before)  # untouched — fallback stays plaintext
        self.assertEqual(err.count("plain text"), 1)

        # A second read must not print a second warning (once per process).
        _rc2, _out2, err2 = self.capture(ca._read_profile_oauth, path)
        self.assertEqual(err2.count("plain text"), 0)

    def test_remove_deletes_the_profiles_store_entry(self) -> None:
        self.set_active(_oauth(access="live", refresh="rt-live"))
        self.assertEqual(self.quiet(ca.cmd_save, "work"), 0)
        profile_file = self.home / "accounts" / "work.json"
        marker = json.loads(profile_file.read_text())[ps.SECRETS_KEY]
        self.assertIn(marker["key"], self.store.slots)

        self.assertEqual(self.quiet(ca.cmd_remove, "work"), 0)
        self.assertFalse(profile_file.exists())
        self.assertNotIn(marker["key"], self.store.slots)


class RefreshTests(_HomeMixin):
    def test_refresh_profile_rotates_and_saves_tokens(self) -> None:
        profile = self.write_profile("work", _oauth(access="old", refresh="rt-1"))
        refreshed = {"access_token": "rotated", "refresh_token": "rt-2", "expires_in": 3600}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(refreshed, None)):
            self.assertEqual(self.quiet(ca.cmd_refresh, "work"), 0)
        saved = ca._read_profile_oauth(profile)
        assert saved is not None
        self.assertEqual(saved["accessToken"], "rotated")
        self.assertEqual(saved["refreshToken"], "rt-2")

    def test_refresh_active_syncs_into_matching_profile(self) -> None:
        oauth = _oauth(access="old", refresh="rt-1")
        profile = self.write_profile("work", oauth)
        self.set_active(oauth)
        self.mark_current("work")
        refreshed = {"access_token": "rotated", "expires_in": 3600}  # endpoint reuses refresh token
        with mock.patch.object(ca, "_oauth_refresh", return_value=(refreshed, None)):
            self.assertEqual(self.quiet(ca.cmd_refresh, None), 0)
        self.assertEqual(ca._read_profile_oauth(profile)["accessToken"], "rotated")
        active = self.active_oauth()
        assert active is not None
        self.assertEqual(active["accessToken"], "rotated")

    def test_refresh_all_never_rotates_the_live_claude_code_login(self) -> None:
        # Rotating the live login revokes the token every running Claude Code
        # session holds, and a failed keychain write-back strands it entirely.
        oauth = _oauth(access="old", refresh="rt-1")
        profile = self.write_profile("work", oauth)
        self.set_active(oauth)
        self.mark_current("work")
        with mock.patch.object(ca, "_oauth_refresh") as refresh:
            self.assertEqual(self.quiet(ca.cmd_refresh, "--all"), 0)
        refresh.assert_not_called()
        self.assertEqual(self.active_oauth()["refreshToken"], "rt-1")
        self.assertEqual(ca._active_profile(), profile)

    def _saved_with_identity(self, email: str) -> Path:
        profile = self.home / "accounts" / "work.json"
        ca._write_profile(profile, _oauth(access="old", refresh="rt-saved"), {"email": email, "name": "User"})
        self.mark_current("work")
        return profile

    def test_refresh_after_claude_code_rotated_the_live_token_syncs_the_live_one(self) -> None:
        # Claude Code rotated the token after `save`: the saved copy is spent, so
        # the fingerprint no longer matches. The account email still does.
        profile = self._saved_with_identity("user@example.com")
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "user@example.com"}}), encoding="utf-8"
        )
        self.set_active(_oauth(access="live", refresh="rt-live"))
        with mock.patch.object(ca, "_oauth_refresh") as refresh:
            self.assertEqual(self.quiet(ca.cmd_refresh, "--all"), 0)
        refresh.assert_not_called()
        self.assertEqual(self.active_oauth()["refreshToken"], "rt-live")
        self.assertEqual(ca._read_profile_oauth(profile)["refreshToken"], "rt-live")

    def test_refresh_never_overwrites_live_creds_of_a_different_account(self) -> None:
        self._saved_with_identity("user@example.com")
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "other@example.com"}}), encoding="utf-8"
        )
        self.set_active(_oauth(access="live", refresh="rt-live"))
        refreshed = {"access_token": "rotated", "refresh_token": "rt-2", "expires_in": 3600}
        with mock.patch.object(ca, "_oauth_refresh", return_value=(refreshed, None)):
            self.assertEqual(self.quiet(ca.cmd_refresh, "--all"), 0)
        self.assertIsNone(ca._active_profile())
        self.assertEqual(self.active_oauth()["refreshToken"], "rt-live")

    def test_refresh_active_refuses_to_overwrite_a_concurrent_cli_rotation(self) -> None:
        original = _oauth(access="old", refresh="rt-old")
        newer = _oauth(access="newer-cli-token", refresh="rt-from-cli")
        self.set_active(original)

        def refresh(token: str):
            self.assertEqual(token, "rt-old")
            self.set_active(newer)
            return {"access_token": "stale-response", "refresh_token": "rt-stale", "expires_in": 3600}, None

        with mock.patch.object(ca, "_oauth_refresh", side_effect=refresh):
            self.assertEqual(self.quiet(ca.cmd_refresh, None), 1)

        self.assertEqual(self.active_oauth()["refreshToken"], "rt-from-cli")

    def test_refresh_revoked_token_fails(self) -> None:
        self.write_profile("work", _oauth(refresh="rt-dead"))
        with mock.patch.object(ca, "_oauth_refresh", return_value=(None, "revoked: rejected")):
            self.assertEqual(self.quiet(ca.cmd_refresh, "work"), 1)


class LoginSwitchTests(_HomeMixin):
    def test_login_switch_saves_the_new_account(self) -> None:
        fresh = _oauth(access="at-new", refresh="rt-new")

        def run_login(*args, **kwargs):
            self.set_active(fresh)  # simulate `claude auth login` writing new creds
            return mock.Mock(returncode=0)

        with (
            mock.patch.object(ca, "ensure_tool", return_value=True),
            mock.patch.object(ca.subprocess, "run", side_effect=run_login) as run,
        ):
            self.assertEqual(self.quiet(ca.cmd_login_switch, "new"), 0)
        self.assertEqual(run.call_args.args[0], ["claude", "auth", "login"])
        saved = ca._read_profile_oauth(self.home / "accounts" / "new.json")
        assert saved is not None
        self.assertEqual(saved["refreshToken"], "rt-new")

    def _config_account(self, email: str, name: str) -> None:
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": email, "displayName": name}}),
            encoding="utf-8",
        )

    def test_login_switch_stores_identity_when_config_refreshes(self) -> None:
        self._config_account("old@x.co", "Old")  # outgoing account
        fresh = _oauth(access="at-new", refresh="rt-new")

        def run_login(*args, **kwargs):
            self.set_active(fresh)
            self._config_account("new@x.co", "New")  # login refreshed the config
            return mock.Mock(returncode=0)

        with (
            mock.patch.object(ca, "ensure_tool", return_value=True),
            mock.patch.object(ca.subprocess, "run", side_effect=run_login),
        ):
            self.assertEqual(self.quiet(ca.cmd_login_switch, "new"), 0)
        stored = ca._read_profile_identity(self.home / "accounts" / "new.json")
        self.assertEqual(stored, {"email": "new@x.co", "name": "New"})

    def test_login_switch_skips_stale_config_identity(self) -> None:
        self._config_account("old@x.co", "Old")  # config never updates during login
        fresh = _oauth(access="at-new", refresh="rt-new")

        def run_login(*args, **kwargs):
            self.set_active(fresh)  # new token, but oauthAccount stays stale
            return mock.Mock(returncode=0)

        with (
            mock.patch.object(ca, "ensure_tool", return_value=True),
            mock.patch.object(ca.subprocess, "run", side_effect=run_login),
        ):
            self.assertEqual(self.quiet(ca.cmd_login_switch, "new"), 0)
        # The stale outgoing email must NOT be attributed to the new profile.
        self.assertIsNone(ca._read_profile_identity(self.home / "accounts" / "new.json"))

    def test_cancelled_login_restores_previous_session(self) -> None:
        self.set_active(_oauth(access="at-old", refresh="rt-old"))
        with (
            mock.patch.object(ca, "ensure_tool", return_value=True),
            mock.patch.object(ca.subprocess, "run", return_value=mock.Mock(returncode=1)),
        ):
            self.assertEqual(self.quiet(ca.cmd_login_switch, "new"), 1)
        active = self.active_oauth()
        assert active is not None
        self.assertEqual(active["refreshToken"], "rt-old")
        self.assertFalse((self.home / "accounts" / "new.json").exists())


class MainDispatchTests(_HomeMixin):
    def test_main_routes_autoswitch(self):
        # Given: cmd_autoswitch is the handler for the "autoswitch" subcommand
        # When: main() dispatches "autoswitch"
        with mock.patch.object(ca, "cmd_autoswitch", return_value=0) as auto:
            rc = ca.main(["autoswitch"])
        # Then: it delegates to cmd_autoswitch (not the unknown-command fallback)
        auto.assert_called_once_with()
        self.assertEqual(rc, 0)


class AutoswitchCommandTests(_HomeMixin):
    """cmd_autoswitch supplies claude-specific data to the shared engine."""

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
    def _snapshot(used_pct=None, error=None) -> cu.UsageSnapshot:
        """A snapshot reporting *used_pct* in BOTH quota windows.

        Which window the trigger reads is a config choice (``switch_window``),
        so a fixture that filled only one would make every test here pass or
        fail on that setting instead of on the behaviour under test.
        """
        def window(minutes: int) -> cu.UsageWindow | None:
            if used_pct is None:
                return None
            return cu.UsageWindow(
                percentage=used_pct, reset_time=None, window_minutes=minutes
            )

        return cu.UsageSnapshot(
            five_hour=window(300),
            seven_day=window(7 * 24 * 60),
            plan="max",
            refreshed_at=1,
            error=error,
        )

    def test_the_weekly_window_decides_when_the_5h_window_is_unavailable(self):
        # Given: no 5-hour figure (the usage table renders it "—") while the
        # weekly quota is 93% spent, and a spare account is fresh. Default
        # config: no `switch_window` written.
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.mark_current("alpha")

        def fake_fetch(access_token, *, plan=None, timeout=20, account=None):
            pct = 93 if access_token == "at-alpha" else 5
            return cu.UsageSnapshot(
                five_hour=None,
                seven_day=cu.UsageWindow(
                    percentage=pct, reset_time=None, window_minutes=7 * 24 * 60
                ),
                plan="max",
                refreshed_at=1,
                error=None,
            )

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch, \
                mock.patch.object(ca, "_autoswitch_resume", return_value=False):
            rc, out, err = self.capture(ca.cmd_autoswitch)

        # Then: it switches on the weekly figure instead of reporting "could
        # not determine usage" because only the 5-hour window was missing
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("beta")
        self.assertNotIn("Could not determine usage", out + err)

    def test_autoswitch_uses_the_live_token_after_claude_rotates_it(self):
        self._enable_autoswitch(switch_when_used_pct=100, switch_window="either")
        ca._write_profile(
            self.home / "accounts" / "alpha.json",
            _oauth(access="at-old", refresh="rt-old"),
            {"email": "alpha@example.test"},
        )
        self.write_profile(
            "beta", _oauth(access="at-beta", refresh="rt-beta", expires_in_ms=48 * 3600 * 1000)
        )
        self.mark_current("alpha")
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "alpha@example.test"}}),
            encoding="utf-8",
        )
        self.set_active(_oauth(access="at-live", refresh="rt-live"))

        def fetch(token, **_kwargs):
            return {
                "at-old": self._snapshot(error="HTTP 401 from usage endpoint"),
                "at-live": self._snapshot(100),
                "at-beta": self._snapshot(0),
            }[token]

        with (
            mock.patch.object(cu, "fetch_usage", side_effect=fetch),
            mock.patch.object(ca, "have", return_value=False),
        ):
            self.assertEqual(self.quiet(ca.main, ["autoswitch"]), 0)

        self.assertEqual(self.active_oauth()["accessToken"], "at-beta")

    def test_candidates_are_probed_via_their_own_token_never_the_live_creds(self):
        # Given: two profiles, both at/above the switch threshold (no qualifying candidate)
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.mark_current("alpha")

        probed: list[str] = []

        def fake_fetch(access_token, *, plan=None, timeout=20, account=None):
            probed.append(access_token)
            return self._snapshot(95 if access_token == "at-alpha" else 92)

        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch") as switch, \
                mock.patch.object(ca, "_write_active_oauth") as write_active:
            rc = self.quiet(ca.cmd_autoswitch)

        # Then: only the profiles' OWN access tokens were probed — never the live
        # credentials file/keychain was written during probing (no switch triggered)
        self.assertEqual(rc, 0)
        self.assertEqual(set(probed), {"at-alpha", "at-beta"})
        switch.assert_not_called()
        write_active.assert_not_called()

    def test_a_candidate_probe_error_is_skipped_without_crashing(self):
        # Given: active is over threshold; beta errors (401) on probe, gamma qualifies
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.write_profile("gamma", _oauth(access="at-gamma", refresh="rt-gamma"))
        self.mark_current("alpha")

        def fake_fetch(access_token, *, plan=None, timeout=20, account=None):
            if access_token == "at-alpha":
                return self._snapshot(95)
            if access_token == "at-beta":
                return self._snapshot(error="HTTP 401 from usage endpoint")
            return self._snapshot(10)  # gamma: genuinely below threshold

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch:
            rc = self.quiet(ca.cmd_autoswitch)

        # Then: it does not crash, skips the errored candidate, and still finds gamma
        # (this also proves the triggered switch delegates to cmd_switch by name)
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("gamma")

    def test_disabled_config_is_a_clear_no_op_with_zero_probes(self):
        # Given: auto-switch is NOT enabled (default config — nothing written)
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.mark_current("alpha")

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage") as fetch:
            rc, out, err = self.capture(ca.cmd_autoswitch)

        # Then: no usage probe ever happens, and the user sees a clear reason why
        self.assertEqual(rc, 0)
        fetch.assert_not_called()
        self.assertIn("Auto-switch is disabled", out + err)

    def test_a_switch_is_rendered_readably_naming_both_profiles(self):
        # Given: active is over threshold and a clear lower-usage candidate exists
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.mark_current("alpha")

        def fake_fetch(access_token, *, plan=None, timeout=20, account=None):
            return self._snapshot(95 if access_token == "at-alpha" else 10)

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0):
            rc, out, err = self.capture(ca.cmd_autoswitch)

        # Then: the user sees both profile names, readably, not just a bare reason code
        self.assertEqual(rc, 0)
        combined = out + err
        self.assertIn("alpha", combined)
        self.assertIn("beta", combined)
        self.assertNotEqual(combined.strip(), "switched")

    def test_no_candidate_is_rendered_readably_naming_the_active_profile(self):
        # Given: active is over threshold and every other profile is too
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.mark_current("alpha")

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage", return_value=self._snapshot(95)):
            rc, out, err = self.capture(ca.cmd_autoswitch)

        # Then: the user sees a readable "no account to switch to" explanation
        self.assertEqual(rc, 0)
        combined = out + err
        self.assertIn("alpha", combined)
        self.assertNotEqual(combined.strip(), "no_candidate")


    # ── restart ladder ───────────────────────────────────────────────────────

    def _given_a_switch_is_due(self, *, inside_claude: str | None = None) -> None:
        """alpha active and exhausted, beta a clear lower-usage candidate.

        *inside_claude* names the Claude Code env marker to leave set; by
        default every marker is cleared, so the run counts as "not launched
        from inside a claude session".
        """
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for marker in _CLAUDE_SESSION_MARKERS:
            os.environ.pop(marker, None)
        if inside_claude is not None:
            os.environ[inside_claude] = "1"
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.mark_current("alpha")

    def _autoswitch_while_limited(
        self, *, live_pct=None, seen_ago=30, beta_known=True, last_pct=None, error="HTTP 429 from usage endpoint"
    ) -> tuple[mock.Mock, str]:
        """cmd_autoswitch while active alpha's lookup fails with *error* and spare beta is
        fresh. *live_pct*: Claude Code's own number; *last_pct*: alpha's last reply, 5 min old."""
        self._enable_autoswitch()
        now = int(time.time())
        alpha_week, beta_week = now + 5 * 86400, now + 86400
        logins = {
            name: {**_oauth(access=f"at-{name}", refresh=f"rt-{name}"), "accountUuid": name, "organizationUuid": "org"}
            for name in ("alpha", "beta")
        }
        for name, oauth in logins.items():
            self.write_profile(name, oauth)
        self.set_active(logins["alpha"])
        self.mark_current("alpha")

        def reply(pct: int, week: int) -> dict:
            at = datetime.fromtimestamp(week, timezone.utc).isoformat()
            return {name: {"utilization": pct, "resets_at": at} for name in ("five_hour", "seven_day")}

        cache = {}
        if beta_known:
            cache["beta/org"] = {"fetched_at": now - 300, "reply": reply(10, beta_week)}
        if last_pct is not None:
            cache["alpha/org"] = {"fetched_at": now - 300, "reply": reply(last_pct, alpha_week)}
        cu._cache_path().parent.mkdir(parents=True, exist_ok=True)
        cu._cache_path().write_text(json.dumps(cache), encoding="utf-8")
        if live_pct is not None:
            window = {"used_percentage": live_pct, "resets_at": alpha_week}
            entry = {"seen_at": now - seen_ago, "five_hour": window, "seven_day": window}
            cu._live_path().write_text(json.dumps({str(alpha_week): entry}), encoding="utf-8")

        def request(token, **_kwargs):
            return error if token == "at-alpha" else reply(10, beta_week)

        with mock.patch.object(cu, "_request_usage", side_effect=request), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch, \
                mock.patch.object(ca, "_autoswitch_resume", return_value=False):
            _rc, out, err = self.capture(ca.cmd_autoswitch)
        return switch, out + err

    def test_a_rate_limited_active_account_switches_on_claude_codes_own_numbers(self):
        switch, _ = self._autoswitch_while_limited(live_pct=95)
        switch.assert_called_once_with("beta")

    def test_a_rate_limited_active_account_below_the_threshold_stays(self):
        switch, text = self._autoswitch_while_limited(live_pct=40)
        switch.assert_not_called()
        self.assertNotIn("Could not determine usage", text)

    def test_live_numbers_that_are_old_or_may_be_another_accounts_never_switch(self):
        for case in ({"seen_ago": 11 * 60}, {"beta_known": False}):
            with self.subTest(case):
                switch, text = self._autoswitch_while_limited(live_pct=95, **case)
                switch.assert_not_called()
                self.assertIn("Could not determine usage", text)

    def test_live_numbers_stand_in_for_a_429_only(self):
        switch, _ = self._autoswitch_while_limited(live_pct=95, error="HTTP 401 from usage endpoint")
        switch.assert_not_called()

    def test_the_last_reply_alone_never_switches_a_rate_limited_account(self):
        switch, _ = self._autoswitch_while_limited(last_pct=95)
        switch.assert_not_called()

    def _fetch_alpha_exhausted(self, access_token, *, plan=None, timeout=20, account=None):
        return self._snapshot(95 if access_token == "at-alpha" else 10)

    def _autoswitch_on_a_tty(self, fake_run) -> tuple[int, str]:
        """cmd_autoswitch with a stdout that is a terminal and *fake_run* for spawns."""
        out, err = _TtyStringIO(), io.StringIO()
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "cmd_switch", return_value=0), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run", side_effect=fake_run), \
                redirect_stdout(out), redirect_stderr(err):
            rc = ca.cmd_autoswitch()
        return rc, out.getvalue() + err.getvalue()

    def test_an_interactive_switch_resumes_the_conversation_in_a_new_process(self):
        # Given: a switch is due, on a terminal, not from inside a claude session
        self._given_a_switch_is_due()
        spawned: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            spawned.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        # When: cmd_autoswitch runs
        rc, _ = self._autoswitch_on_a_tty(fake_run)

        # Then: exactly one NEW claude session was started to continue the most
        # recent conversation — nothing was signalled, killed or restarted
        self.assertEqual(rc, 0)
        self.assertEqual(spawned, [["claude", "--continue"]])

    def test_a_switch_driven_from_inside_a_claude_session_never_resumes_itself(self):
        # Given: the same switch, but this command was launched from inside a
        # running Claude Code session — `claude --continue` would target THAT
        # session (docs/autoswitch-hot-reload-spike.md, claude section)
        for marker in _CLAUDE_SESSION_MARKERS:
            with self.subTest(marker=marker):
                self.setUp()
                self._given_a_switch_is_due(inside_claude=marker)
                spawned: list[list[str]] = []

                def fake_run(cmd, spawned=spawned, **kwargs):
                    spawned.append(list(cmd))
                    return subprocess.CompletedProcess(args=cmd, returncode=0)

                # When: cmd_autoswitch runs on a terminal
                rc, report = self._autoswitch_on_a_tty(fake_run)

                # Then: nothing is spawned at all, the switch still succeeds,
                # and the user is told to restart by hand
                self.assertEqual(rc, 0)
                self.assertEqual(spawned, [])
                self.assertIn("restart your session", report)

    def test_an_unattended_switch_spawns_nothing_and_says_to_restart_by_hand(self):
        # Given: a switch is due, but nothing is attached to a terminal
        self._given_a_switch_is_due()

        # When: cmd_autoswitch runs (capture's plain StringIO is not a tty)
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=self._fetch_alpha_exhausted), \
                mock.patch.object(ca, "cmd_switch", return_value=0), \
                mock.patch.object(ca, "have", return_value=True), \
                mock.patch.object(ca.subprocess, "run") as spawn:
            rc, out, err = self.capture(ca.cmd_autoswitch)

        # Then: a background poll spawns NOTHING, and says so in words
        self.assertEqual(rc, 0)
        spawn.assert_not_called()
        self.assertIn("restart your session", out + err)

    def test_a_failed_resume_does_not_turn_a_successful_switch_into_a_failure(self):
        # Given: a switch is due on a terminal, but the resume command fails
        self._given_a_switch_is_due()

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(args=cmd, returncode=1)

        # When: cmd_autoswitch runs
        rc, report = self._autoswitch_on_a_tty(fake_run)

        # Then: the switch already happened, so it still reports success — with
        # a fallback telling the user to restart manually
        self.assertEqual(rc, 0)
        self.assertIn("alpha", report)
        self.assertIn("beta", report)
        self.assertIn("restart your session", report)

    def test_a_candidate_reporting_an_error_is_skipped_even_when_it_has_a_window(self):
        # Given: beta's snapshot carries BOTH a probe error and a usage window
        # low enough to make it the emptiest candidate; gamma is honestly free
        self._enable_autoswitch()
        self.set_active(_oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("alpha", _oauth(access="at-alpha", refresh="rt-alpha"))
        self.write_profile("beta", _oauth(access="at-beta", refresh="rt-beta"))
        self.write_profile("gamma", _oauth(access="at-gamma", refresh="rt-gamma"))
        self.mark_current("alpha")

        def fake_fetch(access_token, *, plan=None, timeout=20, account=None):
            if access_token == "at-alpha":
                return self._snapshot(95)
            if access_token == "at-beta":
                return self._snapshot(10, error="HTTP 500 from usage endpoint")
            return self._snapshot(20)

        # When: cmd_autoswitch runs
        with mock.patch.object(ca.claude_usage, "fetch_usage", side_effect=fake_fetch), \
                mock.patch.object(ca, "cmd_switch", return_value=0) as switch:
            rc = self.quiet(ca.cmd_autoswitch)

        # Then: the errored candidate is skipped on the strength of its error
        # alone — a window that came back with an error is not trustworthy data
        self.assertEqual(rc, 0)
        switch.assert_called_once_with("gamma")


if __name__ == "__main__":
    unittest.main()
