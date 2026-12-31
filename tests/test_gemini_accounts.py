from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

from ai_accounts import _utils as u
from ai_accounts import gemini_accounts as ga
from ai_accounts import gemini_usage as gu
from ai_accounts._present import _ANSI_RE
from ai_accounts.usage_format import UsageWindow


class _TtyStringIO(io.StringIO):
    """A capture buffer that reports itself as a terminal.

    ``cmd_autoswitch`` reads ``sys.stdout.isatty()`` to decide whether there is
    a session to restart into; a plain StringIO is correctly seen as unattended.
    """

    def isatty(self) -> bool:
        return True

def _jwt(payload: ga.JsonDict) -> str:
    def encode(value: object) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode(payload)}.sig"


def _creds(
    sub: str,
    email: str,
    *,
    refresh_token: str = "rt-old",
    access_token: str = "at-old",
    expires_in_ms: int = 3600 * 1000,
) -> ga.JsonDict:
    exp = int(time.time()) + expires_in_ms // 1000
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": _jwt({"email": email, "sub": sub, "exp": exp}),
        "token_type": "Bearer",
        "expiry_date": int(time.time() * 1000) + expires_in_ms,
    }


def _usage(
    email: str = "a@x.com", *, error: str | None = None
) -> gu.UsageSnapshot:
    return gu.UsageSnapshot(
        UsageWindow(6, 2_000_000_000, 10080),
        UsageWindow(25, 2_000_000_000, 300),
        UsageWindow(0, 2_000_000_000, 10080),
        None,
        email,
        "Pro",
        2_000_000_000,
        error,
    )


class _HomeMixin(unittest.TestCase):
    home: Path = Path()
    active: ga.JsonDict | None = None

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "antigravity"
        (self.home / "accounts").mkdir(parents=True)
        env = mock.patch.dict(
            os.environ, {"ANTIGRAVITY_HOME": str(self.home)}, clear=False
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ANTIGRAVITY_ACCOUNT_DIR", None)
        os.environ.pop("ANTIGRAVITY_OAUTH_JSON", None)
        self.active = None

        # No test may reach Google. Default every case to "client credentials
        # unresolvable", which is exactly the agy-CLI fallback branch; the direct
        # OAuth tests below opt in explicitly.
        creds = mock.patch.object(ga, "_client_credentials", return_value=None)
        creds.start()
        self.addCleanup(creds.stop)

        read = mock.patch.object(ga, "_read_cli_keyring_secret", side_effect=self._secret)
        write = mock.patch.object(ga, "_write_cli_auth_text", side_effect=self._write)
        delete = mock.patch.object(ga, "_delete_cli_auth", side_effect=self._delete)
        read.start()
        write.start()
        delete.start()
        self.addCleanup(read.stop)
        self.addCleanup(write.stop)
        self.addCleanup(delete.stop)

    def _secret(self) -> str | None:
        if self.active is None:
            return None
        return ga._keyring_secret_from_auth(self.active)

    def _write(self, text: str) -> bool:
        value = json.loads(text)
        if ga._keyring_secret_from_auth(value) is None:
            return False
        self.active = value
        return True

    def _delete(self) -> bool:
        self.active = None
        return True

    def set_active(self, payload: ga.JsonDict) -> None:
        self.active = payload.copy()

    def write_profile(self, name: str, payload: ga.JsonDict) -> Path:
        path = self.home / "accounts" / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def mark_current(self, name: str) -> None:
        (self.home / "accounts" / ".current-profile").write_text(
            name, encoding="utf-8"
        )

    def quiet(self, function, *args) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return function(*args)

    def capture(self, function, *args) -> tuple[int, str, str]:
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = function(*args)
        return result, output.getvalue(), error.getvalue()


class SafeSwitchRegressionTests(_HomeMixin):
    def test_expired_target_refresh_failure_preserves_keyring(self):
        original = _creds("sub-old", "old@example.test")
        self.set_active(original)
        self.write_profile("next", _creds("sub-new", "new@example.test", refresh_token="rt-next", expires_in_ms=-1000))
        with mock.patch.object(ga, "_direct_refresh_auth", return_value=(None, "network timeout")):
            self.assertEqual(self.quiet(ga.cmd_switch, "next"), 1)
        self.assertEqual(self.active["refresh_token"], original["refresh_token"])
        self.assertEqual(self.active["id_token"], original["id_token"])

    def test_expired_target_refreshes_before_keyring_switch(self):
        original = _creds("sub-old", "old@example.test", refresh_token="rt-old")
        self.set_active(original)
        target = _creds("sub-new", "new@example.test", refresh_token="rt-next", expires_in_ms=-1000)
        self.write_profile("next", target)
        observed = []
        def refresh(auth):
            observed.append(auth["refresh_token"])
            self.assertEqual(self.active["id_token"], original["id_token"])
            return {**auth, "access_token": "fresh", "expiry_date": int(time.time()*1000) + 3600000}, None
        with mock.patch.object(ga, "_direct_refresh_auth", side_effect=refresh):
            self.assertEqual(self.quiet(ga.cmd_switch, "next"), 0)
        self.assertEqual(observed, ["rt-next"])
        self.assertEqual(self.active["access_token"], "fresh")


class StoragePathTests(unittest.TestCase):
    def test_default_storage_is_ai_accounts_owned(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(ga.Path, "home", return_value=Path("/tmp/home")),
        ):
            self.assertEqual(
                ga._antigravity_dir(), Path("/tmp/home/.ai-accounts/antigravity")
            )
            self.assertEqual(
                ga._account_dir(), Path("/tmp/home/.ai-accounts/antigravity/accounts")
            )

    def test_legacy_codexbar_store_migrates_with_profiles_and_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            legacy = home / ".codexbar" / "antigravity"
            accounts = legacy / "accounts"
            accounts.mkdir(parents=True)
            (legacy / "oauth_creds.json").write_text("{}", encoding="utf-8")
            (accounts / "work.json").write_text("{}", encoding="utf-8")
            (accounts / ".current-profile").write_text("work", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(ga.Path, "home", return_value=home),
                redirect_stderr(io.StringIO()),
            ):
                moved = ga._antigravity_dir()

            self.assertEqual(moved, home / ".ai-accounts" / "antigravity")
            self.assertTrue((moved / "oauth_creds.json").is_file())
            self.assertTrue((moved / "accounts" / "work.json").is_file())
            self.assertEqual(
                (moved / "accounts" / ".current-profile").read_text(encoding="utf-8"),
                "work",
            )
            self.assertFalse(legacy.exists())


class ClaimsTests(unittest.TestCase):
    def test_claims_decode_identity_and_millisecond_expiry(self) -> None:
        claims = ga._claims_from_auth(
            _creds("sub-123", "a@x.com", expires_in_ms=7_200_000)
        )
        self.assertEqual(claims["email"], "a@x.com")
        self.assertEqual(claims["account_id"], "sub-123")
        expiry = claims["expires_epoch"]
        self.assertIsInstance(expiry, int)
        self.assertAlmostEqual(int(expiry or 0), int(time.time()) + 7200, delta=5)

    def test_refresh_token_marks_session_refreshable(self) -> None:
        claims = ga._claims_from_auth(_creds("sub", "a@x.com"))
        text = ga._ANSI_RE.sub("", "\n".join(ga._claims_lines(claims)))
        self.assertIn("Refreshable by agy", text)
        self.assertNotIn("soon", text)

    def test_a_misfiled_foreign_credential_is_flagged_malformed_not_expired(self) -> None:
        # Given: a genuine credential shape (has access_token/refresh_token/expiry_date)
        self.assertFalse(ga._claims_from_auth(_creds("sub", "a@x.com"))["malformed"])
        # Given: plan.md §2.4 — an x.ai payload dropped into the antigravity dir by
        # mistake. It parses as JSON but carries none of the expected OAuth keys.
        foreign = {
            "https://auth.x.ai::client": {
                "auth_mode": "oidc",
                "email": "a@x.com",
                "refresh_token": "secret-refresh-token",
                "key": "secret-access-token",
            }
        }
        claims = ga._claims_from_auth(foreign)
        # Then: reported as malformed, not silently read as expired/blank
        self.assertTrue(claims["malformed"])
        self.assertIsNone(claims["expires_epoch"])


class KeyringTests(unittest.TestCase):
    def test_keyring_round_trip_preserves_tokens_and_expiry(self) -> None:
        original = _creds("sub", "a@x.com")
        secret = ga._keyring_secret_from_auth(original)
        self.assertIsNotNone(secret)
        restored = ga._auth_from_keyring_secret(secret or "")
        self.assertIsNotNone(restored)
        if restored is None:
            self.fail("expected decoded keyring credentials")
        self.assertEqual(restored["access_token"], original["access_token"])
        self.assertEqual(restored["refresh_token"], original["refresh_token"])
        restored_expiry = restored["expiry_date"]
        original_expiry = original["expiry_date"]
        if not isinstance(restored_expiry, int | float):
            self.fail("expected numeric restored expiry")
        if not isinstance(original_expiry, int | float):
            self.fail("expected numeric original expiry")
        self.assertAlmostEqual(restored_expiry, original_expiry, delta=1000)

    def test_keyring_rejects_credentials_without_refresh_token(self) -> None:
        auth = _creds("sub", "a@x.com")
        del auth["refresh_token"]
        self.assertIsNone(ga._keyring_secret_from_auth(auth))

    def test_keyring_write_hands_over_the_plain_token_payload(self) -> None:
        # Per-platform encoding (the darwin base64 marker) lives in
        # _utils.go_keyring_write — this layer deals in plaintext JSON only.
        auth = _creds("sub", "a@x.com")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"ANTIGRAVITY_HOME": tmp}
        ), mock.patch.object(ga, "_read_cli_keyring_secret", return_value=None), mock.patch.object(
            ga, "_store_keychain_secret", return_value=True
        ) as store:
            self.assertTrue(ga._write_cli_auth_text(json.dumps(auth)))
            # Only the keyring slot is written — no plaintext oauth_creds.json mirror.
            self.assertEqual(list(Path(tmp).iterdir()), [])
        secret = store.call_args.args[0]
        self.assertFalse(secret.startswith("go-keyring-base64:"))
        self.assertEqual(
            json.loads(secret)["token"]["access_token"], auth["access_token"]
        )

    def test_keyring_write_reuses_an_identical_live_secret(self) -> None:
        auth = _creds("sub", "a@x.com")
        secret = ga._keyring_secret_from_auth(auth)
        assert secret is not None
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"ANTIGRAVITY_HOME": tmp}
        ), mock.patch.object(ga, "_read_cli_keyring_secret", return_value=secret), mock.patch.object(
            ga, "_store_keychain_secret", return_value=True
        ) as store:
            self.assertTrue(ga._write_cli_auth_text(json.dumps(auth)))
        store.assert_not_called()

    def test_keyring_secret_round_trip_goes_through_the_os_slot(self) -> None:
        auth = _creds("sub", "a@x.com")
        secret = ga._keyring_secret_from_auth(auth)
        self.assertIsNotNone(secret)
        with mock.patch.object(ga, "go_keyring_read", return_value=secret) as read:
            restored = ga._auth_from_keyring_secret(ga._read_cli_keyring_secret() or "")
        read.assert_called_once_with("gemini", "antigravity")
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored["access_token"], auth["access_token"])


class UsageTests(unittest.TestCase):
    def test_terminal_email_ignores_adjacent_ansi_mode_sequence(self) -> None:
        self.assertEqual(
            gu._terminal_email(b"\x1b[?166mtestuser@example.com"),
            "testuser@example.com",
        )

    def test_rpc_requests_overlap_and_stop_after_complete_port(self) -> None:
        both_started = threading.Barrier(2)

        def post(port, method, context, csrf_token):
            both_started.wait(timeout=2)
            if method == "RetrieveUserQuotaSummary":
                return {"groups": [{"displayName": "Gemini", "buckets": [
                    {"bucketId": "weekly", "remainingFraction": 0.75}
                ]}]}
            return {"userStatus": {"email": "a@x.com", "userTier": {"id": "free-tier"}}}

        with mock.patch.object(gu, "_ports", return_value=[100, 200]), mock.patch.object(
            gu, "_tls_context", return_value=mock.sentinel.context
        ) as tls, mock.patch.object(gu, "_post", side_effect=post) as rpc:
            usage = gu.fetch_usage_from_pid(123, "tok")
        self.assertIsNotNone(usage)
        self.assertEqual(usage.email, "a@x.com")
        self.assertEqual(usage.plan, "Free")
        self.assertEqual(usage.gemini_weekly.percentage, 25)
        self.assertEqual(rpc.call_count, 2)
        tls.assert_called_once_with(100)

    def test_rpc_retries_only_missing_response_on_next_port(self) -> None:
        def post(port, method, context, csrf_token):
            if method == "RetrieveUserQuotaSummary":
                return {"groups": []}
            return None if port == 100 else {"userStatus": {"email": "b@x.com"}}

        with mock.patch.object(gu, "_ports", return_value=[100, 200]), mock.patch.object(
            gu, "_tls_context", return_value=mock.sentinel.context
        ), mock.patch.object(gu, "_post", side_effect=post) as rpc:
            usage = gu.fetch_usage_from_pid(123, "tok")
        self.assertEqual(usage.email, "b@x.com")
        self.assertEqual(rpc.call_count, 3)

    def test_rpc_ignores_a_status_reply_sent_before_agy_is_logged_in(self) -> None:
        # Live agy 1.2.14: the first GetUserStatus can arrive before the keyring
        # session is loaded, carrying only an error and no email or tier. Keeping
        # it blanks the PLAN column for a perfectly healthy account.
        early = {"userStatus": {"cascadeModelConfigData": {
            "errorMessage": "error getting token source: You are not logged into Antigravity."
        }}}

        def post(port, method, context, csrf_token):
            if method == "RetrieveUserQuotaSummary":
                return {"groups": []}
            return early if port == 100 else {
                "userStatus": {"email": "a@x.com", "userTier": {"id": "free-tier"}}
            }

        with mock.patch.object(gu, "_ports", return_value=[100, 200]), mock.patch.object(
            gu, "_tls_context", return_value=mock.sentinel.context
        ), mock.patch.object(gu, "_post", side_effect=post):
            usage = gu.fetch_usage_from_pid(123, "tok")
        self.assertEqual(usage.plan, "Free")
        self.assertEqual(usage.email, "a@x.com")

    def test_payload_schema_keeps_paths_and_types_but_no_values(self) -> None:
        payload = {
            "userStatus": {
                "email": "user@example.com",
                "tier": {"id": "free-tier", "level": 2, "paid": False},
                "configs": [
                    {"label": "A", "mime": {"text/plain": True, "image/png": True}},
                    {"label": None},
                ],
            }
        }
        schema = gu.payload_schema(payload)
        self.assertEqual(schema["userStatus.email"], ["string"])
        self.assertEqual(schema["userStatus.tier.level"], ["number"])
        self.assertEqual(schema["userStatus.tier.paid"], ["boolean"])
        self.assertEqual(schema["userStatus.configs"], ["array"])
        self.assertEqual(schema["userStatus.configs[].label"], ["null", "string"])
        # A map keyed by mime types collapses: a new mime type is data, not API.
        self.assertEqual(schema["userStatus.configs[].mime.{*}"], ["boolean"])
        self.assertNotIn("userStatus.configs[].mime.text/plain", schema)
        self.assertNotIn("user@example.com", json.dumps(schema))

    def test_ports_parse_lsof_listener_rows(self) -> None:
        output = (
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "agy 123 user 10u IPv4 0x0 0t0 TCP 127.0.0.1:63833 (LISTEN)\n"
            "agy 123 user 11u IPv4 0x0 0t0 TCP 127.0.0.1:63834 (LISTEN)\n"
        )
        with mock.patch.object(
            gu.subprocess,
            "run",
            return_value=mock.Mock(stdout=output),
        ):
            self.assertEqual(gu._ports(123), [63833, 63834])

    @unittest.skipIf(gu.pty is None, "requires POSIX pseudo-terminal support")
    def test_background_pty_has_a_terminal_size(self) -> None:
        with mock.patch.object(gu.pty, "openpty", return_value=(10, 11)), mock.patch.object(
            gu.fcntl, "ioctl"
        ) as ioctl:
            self.assertEqual(gu._open_pty(), (10, 11))
        ioctl.assert_called_once_with(
            11, gu.termios.TIOCSWINSZ, gu.struct.pack("HHHH", 50, 160, 0, 0)
        )

    def test_parse_official_quota_groups(self) -> None:
        payload: gu.JsonDict = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {"bucketId": "weekly", "remainingFraction": 0.936},
                        {"bucketId": "five-hour", "remainingFraction": 0.75},
                    ],
                },
                {
                    "displayName": "Claude and GPT models",
                    "buckets": [
                        {"bucketId": "weekly", "remainingFraction": 1.0}
                    ],
                },
            ]
        }
        gemini_week, gemini_session, other_week, other_session = gu._parse_summary(payload)
        self.assertIsNotNone(gemini_week)
        self.assertIsNotNone(gemini_session)
        self.assertIsNotNone(other_week)
        if gemini_week is None or gemini_session is None or other_week is None:
            self.fail("expected parsed quota windows")
        self.assertEqual(gemini_week.percentage, 6)
        self.assertEqual(gemini_session.percentage, 25)
        self.assertEqual(other_week.percentage, 0)
        self.assertIsNone(other_session)

    def test_explicit_weekly_window_does_not_require_weekly_bucket_labels(self) -> None:
        summary: gu.JsonDict = {"response": {"groups": [
            {"displayName": family, "buckets": [{
                "bucketId": "quota", "displayName": "Limit Remaining",
                "window": "weekly", "remainingFraction": 0.75,
            }]}
            for family in ("Gemini Models", "Claude and GPT models")
        ]}}
        status: gu.JsonDict = {"userStatus": {
            "email": "user@example.com",
            "userTier": {"id": "free-tier", "upgradeButtonText": "Upgrade"},
        }}
        snapshot = gu._snapshot(summary, status)
        for window in (snapshot.gemini_weekly, snapshot.other_weekly):
            self.assertIsNotNone(window)
            if window is None:
                self.fail("explicit weekly quota was misclassified")
            self.assertEqual(window.percentage, 25)
            self.assertEqual(window.window_minutes, 10080)
        self.assertIsNone(snapshot.gemini_session)
        self.assertIsNone(snapshot.other_session)
        self.assertEqual((snapshot.email, snapshot.plan), ("user@example.com", "Free"))

    def test_optional_tier_credit_fields_do_not_affect_identity(self) -> None:
        """agy 1.3.3 added ``availableCredits``/``disableTelemetry`` and dropped
        ``upgradeButtonText``; none feed email or PLAN."""
        for tier in (
            {"id": "free-tier"},
            {"id": "free-tier", "availableCredits": [
                {"creditType": "GOOGLE_ONE_AI", "minimumCreditAmountForUsage": "50"},
            ]},
            {"id": "g1-pro-tier", "name": "Google AI Pro", "availableCredits": []},
        ):
            with self.subTest(tier=tier):
                snapshot = gu._snapshot({}, {"userStatus": {
                    "email": "user@example.com", "disableTelemetry": True, "userTier": tier,
                }})
                self.assertEqual(
                    (snapshot.email, snapshot.plan),
                    ("user@example.com", tier.get("name", "Free")),
                )

    def test_explicit_quota_period_overrides_legacy_labels(self) -> None:
        for period, expected_minutes in (("five-hour", 300), ("5h", 300), ("daily", None), ("unknown", None)):
            with self.subTest(period=period):
                snapshot = gu._snapshot({"groups": [{
                    "displayName": "Gemini Models", "buckets": [{
                        "bucketId": "weekly", "window": period,
                        "remainingFraction": 0.5,
                    }],
                }]}, {})
                self.assertIsNone(snapshot.gemini_weekly)
                if expected_minutes is None:
                    self.assertIsNone(snapshot.gemini_session)
                else:
                    self.assertIsNotNone(snapshot.gemini_session)
                    if snapshot.gemini_session is None:
                        self.fail("expected explicit five-hour quota")
                    self.assertEqual(snapshot.gemini_session.window_minutes, expected_minutes)

    def test_spent_bucket_omits_its_fraction_and_reads_full(self) -> None:
        """agy answers in proto3 JSON, which drops default values: a fully
        spent bucket carries no ``remainingFraction`` at all (0.0 is the
        default), so the absent field means 100% used, not "no data"."""
        payload: gu.JsonDict = {
            "groups": [
                {
                    "displayName": "Gemini Models",
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "displayName": "Weekly Limit Remaining",
                            "window": "weekly",
                            "resetTime": "2099-01-01T00:00:00Z",
                        }
                    ],
                }
            ]
        }
        gemini_week, gemini_session, _, _ = gu._parse_summary(payload)
        self.assertIsNotNone(gemini_week)
        if gemini_week is None:
            self.fail("expected a spent weekly window")
        self.assertEqual(gemini_week.percentage, 100)
        self.assertEqual(gemini_week.window_minutes, 7 * 24 * 60)
        self.assertEqual(gemini_week.reset_time, gu._reset_time("2099-01-01T00:00:00Z"))
        self.assertIsNone(gemini_session)

    def test_unidentifiable_bucket_is_not_reported_as_spent(self) -> None:
        """Only a recognisable bucket may read as spent — a malformed payload
        must stay blank rather than cry "100% used"."""
        for bucket in ({}, {"displayName": "Weekly Limit Remaining"}):
            with self.subTest(bucket=bucket):
                self.assertIsNone(gu._window(bucket))

    def test_identity_labels_free_tier_not_pro(self) -> None:
        # Antigravity's free preview reports planName "Pro" for everyone;
        # userTier is the real subscription and must win.
        payload: gu.JsonDict = {
            "userStatus": {
                "email": "a@x.com",
                "userTier": {"id": "free-tier", "name": "Antigravity Starter Quota"},
                "planStatus": {"planInfo": {"planName": "Pro"}},
            }
        }
        self.assertEqual(gu._identity(payload), ("a@x.com", "Free"))

    def test_identity_uses_user_tier_name_for_paid(self) -> None:
        payload: gu.JsonDict = {
            "userStatus": {
                "email": "a@x.com",
                "userTier": {"id": "pro-tier", "name": "Google AI Pro"},
                "planStatus": {"planInfo": {"planName": "Pro"}},
            }
        }
        self.assertEqual(gu._identity(payload), ("a@x.com", "Google AI Pro"))

    def test_identity_falls_back_to_plan_name_without_user_tier(self) -> None:
        payload: gu.JsonDict = {
            "userStatus": {
                "email": "a@x.com",
                "planStatus": {"planInfo": {"planName": "Pro"}},
            }
        }
        self.assertEqual(gu._identity(payload), ("a@x.com", "Pro"))

    @unittest.skipIf(os.name == "nt", "Windows returns the platform error first")
    def test_fetch_usage_without_agy_reports_error(self) -> None:
        with mock.patch.object(gu.shutil, "which", return_value=None):
            self.assertEqual(gu.fetch_usage().error, "agy not found")

    @unittest.skipIf(os.name == "nt", "Windows returns the platform error first")
    def test_fetch_usage_keeps_terminal_email_when_quota_rpc_is_unavailable(self) -> None:
        class ImmediateThread:
            def __init__(self, *, target, args, daemon):
                self.target, self.args = target, args

            def start(self) -> None:
                self.target(*self.args)

        process = mock.Mock(pid=123)
        process.poll.side_effect = [None, 0, 0]
        with (
            mock.patch.object(gu.shutil, "which", return_value="/fake/agy"),
            mock.patch.object(gu, "_open_pty", return_value=(10, 11)),
            mock.patch.object(gu.subprocess, "Popen", return_value=process),
            mock.patch.object(gu.os, "close"),
            mock.patch.object(gu, "_drain", side_effect=lambda _fd, output: output.extend(b"user@example.com")),
            mock.patch.object(gu.threading, "Thread", ImmediateThread),
            mock.patch.object(gu, "fetch_usage_from_pid", return_value=None),
            mock.patch.object(gu.time, "sleep"),
        ):
            snapshot = gu.fetch_usage(timeout=1)
        self.assertEqual(snapshot.email, "user@example.com")
        self.assertEqual(snapshot.error, "agy unavailable")

    @unittest.skipIf(os.name == "nt", "Windows returns the platform error first")
    def test_fetch_usage_spawns_agy_with_the_csrf_token_it_then_sends(self) -> None:
        class ImmediateThread:
            def __init__(self, *, target, args, daemon):
                self.target, self.args = target, args

            def start(self) -> None:
                self.target(*self.args)

        process = mock.Mock(pid=123)
        process.poll.side_effect = [None, 0, 0]
        with (
            mock.patch.object(gu.shutil, "which", return_value="/fake/agy"),
            mock.patch.object(gu, "_open_pty", return_value=(10, 11)),
            mock.patch.object(gu.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(gu.os, "close"),
            mock.patch.object(gu, "_drain"),
            mock.patch.object(gu.threading, "Thread", ImmediateThread),
            mock.patch.object(gu, "fetch_usage_from_pid", return_value=None) as rpc,
            mock.patch.object(gu.time, "sleep"),
        ):
            gu.fetch_usage(timeout=1)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[0], "/fake/agy")
        self.assertTrue(argv[1].startswith("--csrf_token="))
        self.assertEqual(rpc.call_args.args, (123, argv[1].split("=", 1)[1]))

    @unittest.skipIf(os.name == "nt", "Windows returns the platform error first")
    def test_fetch_usage_ctrl_c_stops_agy_and_reraises(self) -> None:
        class ImmediateThread:
            def __init__(self, *, target, args, daemon):
                self.target, self.args = target, args

            def start(self) -> None:
                self.target(*self.args)

        process = mock.Mock(pid=123)
        process.poll.return_value = None
        with (
            mock.patch.object(gu.shutil, "which", return_value="/fake/agy"),
            mock.patch.object(gu, "_open_pty", return_value=(10, 11)),
            mock.patch.object(gu.subprocess, "Popen", return_value=process),
            mock.patch.object(gu.os, "close"),
            mock.patch.object(gu, "_drain"),
            mock.patch.object(gu.threading, "Thread", ImmediateThread),
            mock.patch.object(gu, "fetch_usage_from_pid", return_value=None),
            mock.patch.object(gu.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            with self.assertRaises(KeyboardInterrupt):
                gu.fetch_usage(timeout=5)
        process.terminate.assert_called_once()

    def test_api_schema_prints_types_only_and_flags_parser_health(self) -> None:
        summary = {"response": {"groups": [{"displayName": "Gemini", "buckets": [
            {"bucketId": "weekly", "remainingFraction": 0.5, "resetTime": "2030-01-01T00:00:00Z"}
        ]}]}}
        status = {"userStatus": {"email": "user@example.com", "userTier": {"id": "free-tier"}}}
        out = io.StringIO()
        with (
            mock.patch.object(gu, "fetch_payloads", return_value=((summary, status), None)),
            mock.patch.object(gu, "agy_version", return_value="9.9.9"),
            redirect_stdout(out),
        ):
            self.assertEqual(ga.cmd_api_schema(), 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["agy_version"], "9.9.9")
        self.assertIsNone(result["error"])
        self.assertEqual(
            result["methods"]["GetUserStatus"]["userStatus.email"], ["string"]
        )
        self.assertTrue(result["parsed"]["plan"])
        self.assertTrue(result["parsed"]["gemini_weekly"])
        self.assertFalse(result["parsed"]["other_weekly"])
        self.assertIn("userStatus.email", result["watched"]["GetUserStatus"])
        self.assertIn(
            "response.groups[].buckets[].window",
            result["watched"]["RetrieveUserQuotaSummary"],
        )
        self.assertEqual(result["buckets"], ["Gemini · weekly · ?"])
        self.assertNotIn("user@example.com", out.getvalue())
        self.assertNotIn("0.5", out.getvalue())

    def test_api_schema_reports_the_agy_error_and_fails(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(gu, "fetch_payloads", return_value=(None, "re-login required")),
            mock.patch.object(gu, "agy_version", return_value="9.9.9"),
            redirect_stdout(out),
        ):
            self.assertEqual(ga.cmd_api_schema(), 1)
        result = json.loads(out.getvalue())
        self.assertEqual(result["error"], "re-login required")
        self.assertEqual(result["methods"], {})

    def test_relogin_error_has_an_actionable_label(self) -> None:
        snapshot = _usage(error="re-login required")
        self.assertEqual(gu.format_refreshed_at(snapshot), "RELOGIN")


class ProfileCommandTests(_HomeMixin):
    def test_switch_shows_cached_plan_only_for_matching_account(self):
        self.write_profile("work", _creds("old-id", "old@example.com"))
        ga._cache_snapshot("work", _usage("old@example.com"))
        for replaced in (False, True):
            if replaced:
                self.write_profile("work", _creds("new-id", "new@example.com"))
            with self.subTest(replaced=replaced), \
                    mock.patch("ai_accounts._present.layout_mode", return_value="wide"), \
                    mock.patch("builtins.input", return_value="1"), \
                    mock.patch.object(ga, "cmd_switch", return_value=0):
                rc, output, _ = self.capture(ga.cmd_switch_interactive)
            clean = ga._ANSI_RE.sub("", output)
            self.assertEqual(rc, 0)
            self.assertIn("new@example.com" if replaced else "old@example.com", clean)
            self.assertRegex(clean, r"1\) work\s+\S+\s+" + ("—" if replaced else "Pro"))

    def test_cached_cli_is_read_only_and_config_refresh_override_works(self):
        auth = _creds("test-id", "user@example.com")
        profile = self.write_profile("work", auth)
        with mock.patch.object(ga, "go_keyring_available", return_value=(True, "")):
            self.assertEqual(self.quiet(ga.main, ["config", "set", "agy_list_cached_usage", "true"]), 0)
            ga._cache_snapshot("work", _usage("user@example.com"))
            before = profile.read_bytes()
            with (
                mock.patch.object(gu, "fetch_usage") as fetch,
                mock.patch.object(ga, "_write_cli_auth_text") as write,
                mock.patch.object(ga, "_delete_cli_auth") as delete,
                mock.patch.object(ga, "Spinner") as spinner,
            ):
                _, output, _ = self.capture(ga.main, ["list"])
                fetch.assert_not_called()
                write.assert_not_called()
                delete.assert_not_called()
                spinner.return_value.__enter__.assert_not_called()
            self.assertEqual(profile.read_bytes(), before)
            self.assertIn("25%", output)
            self.assertIn("not their usage right now", output)
            self.set_active(auth)
            self.mark_current("work")
            for command in (["list", "--refresh"], ["usage"]):
                with mock.patch.object(gu, "fetch_usage", return_value=_usage("user@example.com")) as fetch:
                    self.assertEqual(self.quiet(ga.main, command), 0)
                    fetch.assert_called_once()
            self.quiet(ga.main, ["config", "set", "agy_list_cached_usage", "false"])
            with mock.patch.object(gu, "fetch_usage", return_value=_usage("user@example.com")) as fetch:
                self.quiet(ga.main, ["list"])
                fetch.assert_called_once()

    def test_legacy_summary_takes_precedence_and_failed_refresh_keeps_list_snapshot(self):
        self.write_profile("work", _creds("test-id", "user@example.com"))
        snapshot = _usage("user@example.com")
        ga._cache_snapshot("work", snapshot)
        # Older autoswitch probes updated the summary without replacing the list snapshot.
        cache = ga._read_usage_cache()
        cache["work"].update(used=80, reset_time=2_000_000_000)
        ga.atomic_write_json(ga._usage_cache_file(), cache)
        self.assertEqual(ga._cached_snapshot("work", ga._read_usage_cache()), snapshot)
        self.assertEqual(ga._cached_used_pct("work", ga._read_usage_cache()), 80)
        ga._cache_snapshot("work", _usage("user@example.com", error="unavailable"))
        self.assertEqual(ga._cached_snapshot("work", ga._read_usage_cache()), snapshot)

    def test_cached_mode_fetches_only_active_and_keeps_other_cached(self):
        auth = _creds("current-id", "current@example.com", refresh_token="current-token")
        self.write_profile("current", auth)
        self.write_profile("other", _creds("other-id", "other@example.com", refresh_token="other-token"))
        self.set_active(auth)
        self.mark_current("current")
        ga.autoswitch.save_config({"agy_list_cached_usage": True})
        ga._cache_snapshot("other", _usage("other@example.com"))
        fresh = gu.UsageSnapshot(UsageWindow(81, 2_000_000_000, 10080), None, None, None, "current@example.com", "Pro", 2_000_000_000, None)
        with mock.patch.object(gu, "fetch_usage", return_value=fresh) as fetch:
            _, output, _ = self.capture(ga.cmd_list)
        fetch.assert_called_once_with(timeout=8)
        self.assertIn("81%", output)
        self.assertIn("25%", output)
        self.assertIn("show the reading saved at the time in UPDATED", output)
        self.assertIn("1 inactive", output)
        self.assertIn("Only the account in use was queried live", output)
        self.assertEqual(self.active["refresh_token"], "current-token")

    def test_replaced_profile_does_not_inherit_previous_accounts_quota(self):
        self.write_profile("work", _creds("old-id", "old@example.com"))
        ga._cache_snapshot("work", _usage("old@example.com"))
        self.write_profile("work", _creds("new-id", "new@example.com"))
        self.assertIsNone(ga._cached_snapshot("work", ga._read_usage_cache()))
        self.assertIsNone(ga._cached_used_pct("work", ga._read_usage_cache()))

    def test_corrupt_or_legacy_cache_is_treated_as_missing(self):
        self.write_profile("work", _creds("test-id", "user@example.com"))
        ga.autoswitch.save_config({"agy_list_cached_usage": True})
        for content in ("invalid json", "[]", '{"work":{"used":50}}'):
            with self.subTest(content=content):
                ga._usage_cache_file().write_text(content)
                with mock.patch.object(gu, "fetch_usage") as fetch:
                    _, output, _ = self.capture(ga.cmd_list)
                fetch.assert_not_called()
                self.assertIn("No saved usage yet", output)

    def test_save_persists_active_keyring_session(self) -> None:
        self.set_active(_creds("sub-w", "w@x.com", refresh_token="rt-live"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="w@x.com")
        ):
            self.assertEqual(self.quiet(ga.cmd_save, "work"), 0)
        saved = ga._load_profile(self.home / "accounts" / "work.json")
        self.assertEqual(saved["refresh_token"], "rt-live")
        # agy's keyring token carries no identity — email is backfilled from usage.
        self.assertEqual(saved["email"], "w@x.com")

    def test_save_without_session_errors(self) -> None:
        self.assertEqual(self.quiet(ga.cmd_save, "work"), 1)

    def test_switch_activates_profile_in_keyring(self) -> None:
        self.write_profile("work", _creds("sub-w", "w@x.com", refresh_token="rt-work"))
        self.assertEqual(self.quiet(ga.cmd_switch, "work"), 0)
        self.assertIsNotNone(self.active)
        if self.active is None:
            self.fail("expected active session")
        self.assertEqual(self.active["refresh_token"], "rt-work")
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_switch_folds_rotated_outgoing_token_into_profile(self) -> None:
        self.write_profile("old", _creds("sub-o", "o@x.com", refresh_token="rt-stale"))
        self.write_profile("new", _creds("sub-n", "n@x.com", refresh_token="rt-new"))
        active = _creds(
            "sub-o", "o@x.com", refresh_token="rt-stale", access_token="at-rotated"
        )
        self.set_active(active)
        self.mark_current("old")
        self.quiet(ga.cmd_switch, "new")
        old = ga._load_profile(self.home / "accounts" / "old.json")
        self.assertEqual(old["access_token"], "at-rotated")
        self.assertEqual(old["id_token"], active["id_token"])

    def test_list_never_folds_a_foreign_slot_token_into_the_probed_profile(self) -> None:
        profile = self.write_profile("work", _creds("sub", "a@x.com", refresh_token="rt-work"))

        def intrude(**_: object) -> gu.UsageSnapshot:
            self.active = _creds("sub-x", "x@x.com", refresh_token="rt-intruder")
            return _usage()

        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=intrude),
        ):
            self.quiet(ga.cmd_list)
        self.assertEqual(ga._load_profile(profile)["refresh_token"], "rt-work")

    def test_switch_refuses_an_unidentified_foreign_token_for_the_marked_profile(self) -> None:
        # Real agy keyring blobs carry no id_token/email, so identity cannot be
        # compared; the refresh-token fingerprint is the only tie to the profile.
        def agy(refresh_token: str) -> ga.JsonDict:
            return {
                "access_token": "at",
                "refresh_token": refresh_token,
                "token_type": "Bearer",
                "expiry_date": int(time.time() * 1000) + 3600 * 1000,
                "auth_method": "consumer",
            }

        old = self.write_profile("old", {**agy("rt-old"), "email": "o@x.com"})
        self.write_profile("new", {**agy("rt-new"), "email": "n@x.com"})
        self.set_active(agy("rt-intruder"))
        self.mark_current("old")
        self.quiet(ga.cmd_switch, "new")
        self.assertEqual(ga._load_profile(old)["refresh_token"], "rt-old")

    def test_list_matches_codex_claim_columns_and_shows_quota_columns(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", auth)
        self.set_active(auth)
        self.mark_current("active")
        with mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage()):
            result, output, _ = self.capture(ga.cmd_list)
        text = ga._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertIn("ID", text)
        self.assertIn("SESSION", text)
        self.assertNotIn("AUTH", text)
        self.assertIn("sub-a", text)
        self.assertIn("GEMINI 5H USED", text)
        self.assertIn("GEMINI 1W USED", text)
        self.assertIn("CLAUDE/GPT 1W USED", text)
        self.assertIn("refreshable", text)
        self.assertNotIn("soon", text)
        self.assertEqual(text.count("ACTIVE"), 1)

    def test_list_explains_live_and_cached_usage_modes(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", auth)
        self.set_active(auth)
        self.mark_current("active")
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage()),
        ):
            _, live, _ = self.capture(ga.cmd_list)
        self.assertIn("Live mode", live)
        self.assertIn("agy_list_cached_usage true", live)

        self.active = None

        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=True),
            mock.patch.object(ga.gemini_usage, "fetch_usage") as fetcher,
        ):
            _, cached, _ = self.capture(ga.cmd_list)
        fetcher.assert_not_called()
        self.assertIn("1 inactive account(s) show the reading saved", cached)
        self.assertIn("agy-accounts list --refresh", cached)

    def test_cached_list_without_a_reading_explains_how_to_populate_it(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", auth)
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=True),
            mock.patch.object(ga.gemini_usage, "fetch_usage") as fetcher,
        ):
            _, output, _ = self.capture(ga.cmd_list)
        fetcher.assert_not_called()
        self.assertIn("No saved usage yet", output)
        self.assertIn("agy-accounts list --refresh", output)

    def test_list_refresh_forces_a_live_read_when_cached_mode_is_on(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", auth)
        self.set_active(auth)
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=True),
            mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage()) as fetcher,
        ):
            self.assertEqual(self.quiet(lambda: ga.cmd_list(refresh=True)), 0)
        fetcher.assert_called_once_with(timeout=8)

    def test_list_hides_columns_unavailable_from_agy(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        auth.pop("id_token")
        auth["email"] = "a@x.com"
        self.write_profile("active", auth)
        self.set_active(auth)
        self.mark_current("active")
        weekly_usage = gu.UsageSnapshot(
            UsageWindow(6, 2_000_000_000, 10080),
            None,
            UsageWindow(0, 2_000_000_000, 10080),
            None,
            "a@x.com",
            "Pro",
            2_000_000_000,
            None,
        )
        with mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=weekly_usage):
            _, output, _ = self.capture(ga.cmd_list)
        text = ga._ANSI_RE.sub("", output)
        self.assertNotIn("│ ID │", text)
        self.assertNotIn("GEMINI 5H USED", text)
        self.assertNotIn("CLAUDE/GPT 5H USED", text)
        self.assertIn("GEMINI 1W USED", text)

    def test_list_restores_original_keyring_session(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("a", original)
        self.write_profile("b", _creds("sub-b", "b@x.com", refresh_token="rt-b"))
        self.set_active(original)
        self.mark_current("a")
        with mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage()):
            self.quiet(ga.cmd_list)
        self.assertIsNotNone(self.active)
        if self.active is None:
            self.fail("expected restored session")
        self.assertEqual(self.active["refresh_token"], "rt-a")

    def test_list_reuses_identical_snapshots_and_preserves_rows_and_rotation(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        first = self.write_profile("a", original)
        alias = self.write_profile("b", original)
        self.write_profile("c", _creds("sub-c", "c@x.com", refresh_token="rt-c"))
        self.set_active(original)
        self.mark_current("b")

        def fetch(*, timeout):
            if self.active["refresh_token"] == "rt-a":
                # agy rotates the access token on refresh; the refresh token stays.
                self.set_active(
                    _creds("sub-a", "a@x.com", refresh_token="rt-a", access_token="at-rotated")
                )
                return _usage()
            return _usage("c@x.com")

        # This test exercises the live-fetch path (rotation, dedup); force it
        # regardless of `agy_list_cached_usage`'s default.
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(gu, "fetch_usage", side_effect=fetch) as fetcher,
            mock.patch.object(ga, "_print_accounts_table") as table,
        ):
            self.quiet(ga.cmd_list)
        self.assertEqual(fetcher.call_count, 2)
        rows = table.call_args.args[0]
        self.assertEqual([ga._ANSI_RE.sub("", row["profile"]) for row in rows], ["a", "b", "c"])
        self.assertIn("SAME ACCT", rows[0]["status"])
        self.assertIn("ACTIVE", rows[1]["status"])
        self.assertEqual(rows[0]["gemini_weekly"], rows[1]["gemini_weekly"])
        self.assertIn("c@x.com", rows[2]["account"])
        for path in (first, alias):
            self.assertEqual(ga._load_profile(path)["access_token"], "at-rotated")
        self.assertEqual(self.active["access_token"], "at-rotated")

    def test_list_does_not_reuse_failed_snapshot(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("a", original)
        self.write_profile("b", original)
        self.set_active(original)
        # Live-fetch path; force it regardless of the cached-list default.
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(
                gu, "fetch_usage", side_effect=[_usage(error="agy unavailable"), _usage()]
            ) as fetcher,
        ):
            _, output, _ = self.capture(ga.cmd_list)
        self.assertEqual(fetcher.call_count, 2)
        self.assertIn("ERR agy", output)

    def test_list_checks_different_credentials_for_the_same_account(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("a", original)
        self.write_profile("b", _creds("sub-a", "a@x.com", refresh_token="rt-b"))
        self.set_active(original)
        # Live-fetch path; force it regardless of the cached-list default.
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(
                gu, "fetch_usage", side_effect=[_usage(), _usage(error="re-login required")]
            ) as fetcher,
        ):
            _, output, _ = self.capture(ga.cmd_list)
        self.assertEqual(fetcher.call_count, 2)
        self.assertIn("RELOGIN", output)
        self.assertEqual(self.active["refresh_token"], "rt-a")

    def test_list_restores_session_when_fetch_raises(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("b", _creds("sub-b", "b@x.com", refresh_token="rt-b"))
        self.set_active(original)
        # Live-fetch path; force it regardless of the cached-list default.
        with (
            mock.patch.object(ga.autoswitch, "config_flag", return_value=False),
            mock.patch.object(gu, "fetch_usage", side_effect=RuntimeError("failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.quiet(ga.cmd_list)
        self.assertEqual(self.active["refresh_token"], "rt-a")

    def test_usage_shows_only_active_profile(self) -> None:
        active = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", active)
        self.write_profile("other", _creds("sub-b", "b@x.com", refresh_token="rt-b"))
        self.set_active(active)
        self.mark_current("active")
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage()
        ) as fetch:
            result, output, _ = self.capture(lambda: ga.cmd_list(only_active=True))
        text = ga._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertEqual(fetch.call_count, 1)  # only the active profile is activated
        self.assertIn("Current Antigravity account", text)
        self.assertEqual(text.count("ACTIVE"), 1)
        self.assertNotIn("other", text)

    def test_usage_reports_when_no_active_profile(self) -> None:
        self.write_profile("saved", _creds("sub-a", "a@x.com", refresh_token="rt-a"))
        result, output, err = self.capture(lambda: ga.cmd_list(only_active=True))
        text = ga._ANSI_RE.sub("", output + err)
        self.assertEqual(result, 0)
        self.assertNotIn("PROFILE", text)  # no table rendered
        self.assertIn("No active Antigravity account", text)

    def test_list_json_round_trips_profile_and_usage(self) -> None:
        auth = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("active", auth)
        self.set_active(auth)
        self.mark_current("active")
        with (
            mock.patch.object(ga, "go_keyring_available", return_value=(True, "")),
            mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage("a@x.com")),
        ):
            result, output, _ = self.capture(ga.main, ["list", "--json"])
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
                        "gemini_session": {
                            "percent": 25,
                            "remaining_percent": 75,
                            "reset_time": 2_000_000_000,
                            "window_minutes": 300,
                        },
                        "gemini_weekly": {
                            "percent": 6,
                            "remaining_percent": 94,
                            "reset_time": 2_000_000_000,
                            "window_minutes": 10080,
                        },
                        "other_session": None,
                        "other_weekly": {
                            "percent": 0,
                            "remaining_percent": 100,
                            "reset_time": 2_000_000_000,
                            "window_minutes": 10080,
                        },
                        "refreshed_at": 2_000_000_000,
                        "error": None,
                    },
                    "no_quota_api": False,
                }
            ],
        )

    def test_usage_json_empty_array_when_no_active_profile(self) -> None:
        self.write_profile("saved", _creds("sub-a", "a@x.com", refresh_token="rt-a"))
        with mock.patch.object(ga, "go_keyring_available", return_value=(True, "")):
            result, output, _err = self.capture(ga.main, ["usage", "--json"])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output), [])

    def test_list_rejects_quota_from_a_different_account(self) -> None:
        original = _creds("sub-a", "a@x.com", refresh_token="rt-a")
        self.write_profile("a", original)
        self.set_active(original)
        self.mark_current("a")

        def wrong_account(*, timeout: float) -> gu.UsageSnapshot:
            self.set_active(_creds("sub-b", "b@x.com", refresh_token="rt-b"))
            return _usage("b@x.com")

        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", side_effect=wrong_account
        ):
            _, output, _ = self.capture(ga.cmd_list)
        self.assertIn("RELOGIN", ga._ANSI_RE.sub("", output))
        saved = ga._load_profile(self.home / "accounts" / "a.json")
        self.assertEqual(saved["refresh_token"], "rt-a")

    def test_sync_merges_rotated_tokens_without_losing_identity(self) -> None:
        saved = _creds("sub-w", "w@x.com", refresh_token="rt-old")
        profile = self.write_profile("work", saved)
        active = saved.copy()
        active.pop("id_token")
        active["access_token"] = "at-live"
        self.set_active(active)
        self.mark_current("work")
        self.assertEqual(self.quiet(ga.cmd_sync), 0)
        merged = ga._load_profile(profile)
        self.assertEqual(merged["access_token"], "at-live")
        self.assertEqual(merged["id_token"], saved["id_token"])

    def test_save_no_args_derives_name_from_email_with_one_fetch(self) -> None:
        self.set_active(_creds("sub-w", "person@example.com", refresh_token="rt-live"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="person@example.com")
        ) as fetch:
            self.assertEqual(self.quiet(ga.cmd_save), 0)
        # The name lookup and the email backfill share the single RPC.
        self.assertEqual(fetch.call_count, 1)
        saved = ga._load_profile(self.home / "accounts" / "person.json")
        self.assertEqual(saved["refresh_token"], "rt-live")
        self.assertEqual(saved["email"], "person@example.com")

    def test_save_no_args_without_email_falls_back_to_a_per_token_name(self) -> None:
        self.set_active(_creds("sub-w", "person@example.com", refresh_token="rt-live"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="")
        ):
            self.assertEqual(self.quiet(ga.cmd_save), 0)
        self.assertTrue((self.home / "accounts" / "agy-80f301d7.json").is_file())

    def test_save_with_name_still_fetches_exactly_once(self) -> None:
        self.set_active(_creds("sub-w", "w@x.com", refresh_token="rt-live"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="w@x.com")
        ) as fetch:
            self.assertEqual(self.quiet(ga.cmd_save, "work"), 0)
        # No pre-fetch for the named case: only the post-write backfill runs.
        self.assertEqual(fetch.call_count, 1)
        self.assertTrue((self.home / "accounts" / "work.json").is_file())

    def test_remove_no_args_opens_picker_over_all_profiles(self) -> None:
        self.write_profile("personal", _creds("sub-p", "personal@example.com"))
        self.write_profile("work", _creds("sub-w", "work@example.com"))
        with mock.patch("builtins.input", return_value="2"):
            result, output, _ = self.capture(ga.cmd_remove_interactive)
        text = ga._ANSI_RE.sub("", output)
        self.assertEqual(result, 0)
        self.assertIn("1) personal", text)
        self.assertIn("2) work", text)
        self.assertFalse((self.home / "accounts" / "work.json").exists())
        self.assertTrue((self.home / "accounts" / "personal.json").exists())

    def test_remove_no_args_cancel_keeps_every_profile(self) -> None:
        self.write_profile("personal", _creds("sub-p", "personal@example.com"))
        with mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(self.quiet(ga.cmd_remove_interactive), 1)
        self.assertTrue((self.home / "accounts" / "personal.json").exists())

    def test_remove_no_args_reports_when_no_saved_profiles(self) -> None:
        result, _, err = self.capture(ga.cmd_remove_interactive)
        self.assertEqual(result, 1)
        self.assertIn("No saved Antigravity profiles", ga._ANSI_RE.sub("", err))

    def test_help_alias_prints_help(self) -> None:
        result, output, _ = self.capture(lambda: ga.main(["help"]))
        self.assertEqual(result, 0)
        text = _ANSI_RE.sub("", output)
        self.assertIn("agy-accounts save [<name>]", text)
        self.assertIn("agy-accounts remove [<name>]", text)
        self.assertIn("-h | --help | help", text)

    def test_remove_current_profile_clears_marker(self) -> None:
        self.write_profile("work", _creds("sub", "a@x.com"))
        self.mark_current("work")
        self.assertEqual(self.quiet(ga.cmd_remove, "work"), 0)
        self.assertFalse((self.home / "accounts" / ".current-profile").exists())


class ProfileSecretStoreTests(_HomeMixin):
    """Saved-profile tokens live in the OS credential store, not the file."""

    @pytest.fixture(autouse=True)
    def _fake_store(self, profile_store):
        self.store = profile_store

    def _legacy(self, name: str = "work") -> Path:
        return self.write_profile(
            name, _creds("sub-w", "user@example.com", refresh_token="rt-work")
        )

    def test_legacy_profile_migrates_to_metadata_plus_marker(self) -> None:
        path = self._legacy()
        self.assertEqual(self.quiet(ga.cmd_switch, "work"), 0)
        assert self.active is not None
        self.assertEqual(self.active["refresh_token"], "rt-work")

        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        on_disk = json.loads(path.read_text())
        for secret in ("access_token", "refresh_token", "id_token"):
            self.assertNotIn(secret, on_disk)
        self.assertNotIn("rt-work", path.read_text())
        marker = on_disk[ga.ps.SECRETS_KEY]
        self.assertTrue(marker.pop("digest", None))  # whole-blob integrity check, value tested separately
        self.assertEqual(
            marker,
            {
                "store": "ai-accounts",
                "key": "antigravity--work",
                "has_refresh_token": True,
                "fingerprint": ga.ps.fingerprint("rt-work"),
            },
        )
        self.assertIn("expiry_date", on_disk)  # doctor judges expiry from metadata
        self.assertIn("rt-work", self.store.slots["antigravity--work"])
        # Identity (from the id_token that moved to the store) still reads locally.
        claims = ga._read_claims(path)
        assert claims is not None
        self.assertEqual(claims["email"], "user@example.com")
        self.assertEqual(claims["account_id"], "sub-w")
        self.assertTrue(claims["refreshable"])
        self.assertFalse(claims["malformed"])

    def test_second_load_is_a_no_op(self) -> None:
        path = self._legacy()
        first = ga._load_profile(path)
        text, slots = path.read_text(), dict(self.store.slots)
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            second = ga._load_profile(path)
        self.assertEqual(second, first)
        self.assertEqual(path.read_text(), text)
        self.assertEqual(self.store.slots, slots)
        self.assertNotIn("Moved secrets", output.getvalue())

    def test_active_match_and_list_need_no_store_reads(self) -> None:
        path = self._legacy()
        self.quiet(ga._load_profile, path)
        self.set_active(_creds("sub-w", "user@example.com", refresh_token="rt-work"))
        ga.ps._cache.clear()
        self.store.gets = 0
        self.assertEqual(ga._active_profile(), path)
        self.assertEqual(self.quiet(lambda: ga.cmd_list(fetch_usage=False)), 0)
        self.assertEqual(self.store.gets, 0)

    def test_unavailable_store_keeps_the_file_byte_identical(self) -> None:
        self.store.unavailable = True
        path = self._legacy()
        before = path.read_bytes()
        _, out, err = self.capture(ga.cmd_switch, "work")
        ga._load_profile(path)  # a later read in the same process stays quiet
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((out + err).count("No OS credential store"), 1)
        assert self.active is not None
        self.assertEqual(self.active["refresh_token"], "rt-work")

    def test_remove_deletes_the_store_entry(self) -> None:
        path = self._legacy()
        self.quiet(ga._load_profile, path)
        self.assertIn("antigravity--work", self.store.slots)
        self.assertEqual(self.quiet(ga.cmd_remove, "work"), 0)
        self.assertFalse(path.exists())
        self.assertNotIn("antigravity--work", self.store.slots)

    def test_sync_with_a_lost_store_entry_keeps_the_file_metadata(self) -> None:
        auth = {**_creds("sub-w", "user@example.com", refresh_token="rt-work"), "email": "user@example.com"}
        path = self.write_profile("work", auth)
        self.quiet(ga._load_profile, path)
        self.store.slots.clear()  # e.g. the file was synced to a machine without its keychain item
        ga.ps._cache.clear()
        self.set_active(auth)
        self.assertEqual(self.quiet(ga.cmd_sync), 0)
        saved = ga._load_profile(path)
        assert saved is not None
        self.assertEqual(saved["email"], "user@example.com")
        self.assertEqual(saved["refresh_token"], "rt-work")

    def test_save_writes_no_mirror_and_drops_a_stale_one(self) -> None:
        stale = self.home / "oauth_creds.json"
        stale.write_text("{}", encoding="utf-8")
        vendor = self.home.parent / "vendor-oauth.json"
        vendor.write_text('{"vendor": true}', encoding="utf-8")
        os.environ["ANTIGRAVITY_OAUTH_JSON"] = str(vendor)
        self.set_active(_creds("sub-w", "user@example.com", refresh_token="rt-live"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="user@example.com")
        ):
            self.assertEqual(self.quiet(ga.cmd_save, "work"), 0)
        self.assertFalse(stale.exists())
        self.assertEqual(vendor.read_text(), '{"vendor": true}')
        self.assertNotIn("rt-live", (self.home / "accounts" / "work.json").read_text())
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["accounts"])


class LoginAndRefreshTests(_HomeMixin):
    def test_login_switch_uses_the_official_login_and_reads_credentials_after_exit(self) -> None:
        old = _creds("sub-old", "old@example.com", refresh_token="rt-old")
        fresh = _creds("sub-new", "new@example.com", refresh_token="rt-new")
        self.set_active(old)
        process = mock.Mock()

        def launch(argv):
            if argv == ["agy", "login"]:
                self.set_active(fresh)
            else:
                self.set_active(old)
            process.poll.return_value = 0
            return process

        with (
            mock.patch.object(ga, "go_keyring_available", return_value=(True, "")),
            mock.patch.object(ga, "ensure_tool", return_value=True),
            mock.patch.object(
                ga.subprocess, "run", return_value=ga.subprocess.CompletedProcess(
                    ["agy", "--help"], 0, "Available subcommands:\n  login  Sign in to your account\n", ""
                )
            ),
            mock.patch.object(ga.subprocess, "Popen", side_effect=launch),
            mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_usage(email="new@example.com")),
        ):
            self.assertEqual(self.quiet(ga.main, ["login-switch", "new"]), 0)

        saved = ga._load_profile(self.home / "accounts" / "new.json")
        self.assertIsNotNone(saved)
        self.assertEqual(saved["refresh_token"], "rt-new")

    def test_failed_official_login_does_not_save_credentials_written_before_exit(self) -> None:
        old = _creds("sub-old", "old@example.com", refresh_token="rt-old")
        fresh = _creds("sub-new", "new@example.com", refresh_token="rt-new")
        self.set_active(old)
        process = mock.Mock()
        process.poll.side_effect = [None, 2, 2]

        def launch(argv):
            self.set_active(fresh)
            return process

        with mock.patch.object(ga, "ensure_tool", return_value=True), mock.patch.object(
            ga.subprocess, "run", return_value=ga.subprocess.CompletedProcess(
                ["agy", "--help"], 0, "  login  Sign in to your account\n", ""
            )
        ), mock.patch.object(
            ga.subprocess, "Popen", side_effect=launch
        ), mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="new@example.com")
        ), mock.patch.object(ga.time, "sleep"):
            self.assertEqual(self.quiet(ga.cmd_login_switch, "new"), 2)

        self.assertFalse((self.home / "accounts" / "new.json").exists())
        self.assertEqual(self.active["refresh_token"], "rt-old")

    def test_login_switch_saves_session_when_agy_writes_new_credentials(self) -> None:
        fresh = _creds("sub-new", "new@x.com", refresh_token="rt-new")
        process = mock.Mock(pid=123)
        process.poll.return_value = None

        def launch(*args, **kwargs):
            self.set_active(fresh)
            return process

        with mock.patch.object(ga, "ensure_tool", return_value=True), mock.patch.object(
            ga.subprocess, "Popen", side_effect=launch
        ) as popen, mock.patch.object(
            ga.subprocess,
            "run",
            return_value=ga.subprocess.CompletedProcess(["agy", "--help"], 0, "Usage of agy:\n", ""),
        ), mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(email="new@x.com")
        ):
            self.assertEqual(self.quiet(ga.cmd_login_switch, "new"), 0)

        self.assertEqual(popen.call_args.args[0], ["agy"])
        process.terminate.assert_called_once_with()
        saved = ga._load_profile(self.home / "accounts" / "new.json")
        self.assertEqual(saved["refresh_token"], "rt-new")
        # Identity is backfilled from usage, so the saved profile isn't "(unknown)".
        self.assertEqual(saved["email"], "new@x.com")

    def test_cancelled_login_restores_previous_session(self) -> None:
        old = _creds("sub-old", "old@x.com", refresh_token="rt-old")
        self.set_active(old)
        process = mock.Mock(returncode=130)
        process.poll.return_value = 130
        with mock.patch.object(ga, "ensure_tool", return_value=True), mock.patch.object(
            ga.subprocess, "run", return_value=ga.subprocess.CompletedProcess(
                ["agy", "--help"], 0, "  login  Sign in to your account\n", ""
            )
        ), mock.patch.object(
            ga.subprocess, "Popen", return_value=process
        ):
            self.assertEqual(self.quiet(ga.cmd_login_switch, "new"), 130)
        self.assertIsNotNone(self.active)
        if self.active is None:
            self.fail("expected restored session")
        self.assertEqual(self.active["refresh_token"], "rt-old")

    def test_login_switch_refuses_when_only_the_old_session_reappears(self) -> None:
        # A running Antigravity IDE restores the deleted keyring session, so the
        # keyring only ever yields the outgoing credential. login-switch must not
        # save it under the new name — the account is unchanged.
        old = _creds("sub-old", "old@x.com", refresh_token="rt-old")
        self.set_active(old)
        process = mock.Mock(pid=123)
        process.poll.return_value = None

        def launch(*args, **kwargs):
            self.set_active(old)  # IDE re-writes the same session on delete
            return process

        with mock.patch.object(ga, "ensure_tool", return_value=True), mock.patch.object(
            ga.subprocess, "run", return_value=ga.subprocess.CompletedProcess(
                ["agy", "--help"], 0, "Usage of agy:\n", ""
            )
        ), mock.patch.object(
            ga.subprocess, "Popen", side_effect=launch
        ), mock.patch.object(ga.time, "sleep"), mock.patch.object(
            ga, "_LOGIN_TIMEOUT_SECONDS", 0.05
        ):
            self.assertEqual(self.quiet(ga.cmd_login_switch, "new"), 1)

        self.assertFalse((self.home / "accounts" / "new.json").exists())
        self.assertIsNotNone(self.active)
        if self.active is None:
            self.fail("expected restored session")
        self.assertEqual(self.active["refresh_token"], "rt-old")
        process.terminate.assert_called_once_with()

    def test_refresh_profile_uses_agy_and_saves_rotated_tokens(self) -> None:
        profile = self.write_profile("work", _creds("sub", "a@x.com", access_token="old"))

        def refresh() -> gu.UsageSnapshot:
            if self.active is None:
                self.fail("expected activated profile")
            self.active["access_token"] = "rotated"
            return _usage()

        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=refresh):
            self.assertEqual(self.quiet(ga.cmd_refresh, "work"), 0)
        self.assertEqual(ga._load_profile(profile)["access_token"], "rotated")

    def test_refresh_profile_ignores_a_foreign_token_left_in_the_slot(self) -> None:
        # Another agy session rewrote the shared keyring slot between our probe
        # and the read-back. Folding that blob back would hand "work" another
        # account's tokens — the shuffle that put saved profiles on the wrong
        # Google account.
        profile = self.write_profile("work", _creds("sub", "a@x.com", refresh_token="rt-work"))

        def intrude(**_: object) -> gu.UsageSnapshot:
            self.active = _creds("sub-x", "x@x.com", refresh_token="rt-intruder")
            return _usage()

        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=intrude):
            self.quiet(ga.cmd_refresh, "work")
        self.assertEqual(ga._load_profile(profile)["refresh_token"], "rt-work")

    def test_refresh_failure_restores_original_session(self) -> None:
        old = _creds("sub-old", "old@x.com", refresh_token="rt-old")
        self.set_active(old)
        self.write_profile("work", _creds("sub", "a@x.com", refresh_token="rt-work"))
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_usage(error="agy unavailable")
        ):
            self.assertEqual(self.quiet(ga.cmd_refresh, "work"), 1)
        self.assertIsNotNone(self.active)
        if self.active is None:
            self.fail("expected restored session")
        self.assertEqual(self.active["refresh_token"], "rt-old")


def _quota(
    used: int, *, error: str | None = None, email: str = "work@example.com"
) -> gu.UsageSnapshot:
    """Placeholder agy snapshot whose every live window sits at *used* percent.

    *email* is who the live session belongs to: ``_validated_usage`` discards a
    reading whose email does not match the profile it was taken for, so a fake
    that probes several profiles has to answer as whichever one is live.
    """
    return gu.UsageSnapshot(
        UsageWindow(used, 2_000_000_000, 10080),
        UsageWindow(used, 2_000_000_000, 300),
        None,
        None,
        email,
        "Free",
        2_000_000_000,
        error,
    )


class _AutoswitchMixin(_HomeMixin):
    """_HomeMixin plus a throwaway ai-accounts config, so no real one is read."""

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(
            os.environ,
            {"AI_ACCOUNTS_CONFIG_JSON": str(self.home / "config.json")},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        self.write_config(enabled=True)

    def write_config(self, **values: object) -> None:
        # notify="none" keeps the engine from firing a real desktop notification.
        settings: dict[str, object] = {"notify": "none"}
        settings.update(values)
        (self.home / "config.json").write_text(
            json.dumps(settings), encoding="utf-8"
        )

    def given_active(self, name: str, *others: str) -> None:
        """*name* is the live session; *others* are saved but never activated."""
        self.write_profile(name, _creds(f"sub-{name}", f"{name}@example.com"))
        self.set_active(_creds(f"sub-{name}", f"{name}@example.com"))
        self.mark_current(name)
        for other in others:
            self.write_profile(other, _creds(f"sub-{other}", f"{other}@example.com"))


class AgyAutoswitchProbeTests(_AutoswitchMixin):
    def test_a_different_live_accounts_quota_cannot_trigger_a_switch(self) -> None:
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")
        with mock.patch.object(ga, "_slot_readers_running", return_value=True), \
                mock.patch.object(gu, "fetch_usage", return_value=_quota(100, email="other@example.com")):
            self.quiet(ga.cmd_autoswitch)
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(encoding="utf-8"), "work")
        self.assertNotIn("work", ga._read_usage_cache())

    def test_a_live_reader_keeps_the_quota_check_to_the_active_account(self) -> None:
        # Given: an exhausted active account, two untouched alternatives, and
        # something else holding the credential slot
        self.given_active("work", "spare", "backup")
        calls: list[float] = []

        def fetch(timeout: float = 15) -> gu.UsageSnapshot:
            calls.append(timeout)
            return _quota(96)

        # When: autoswitch runs
        with (
            mock.patch.object(ga, "_slot_readers_running", return_value=True),
            mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch),
        ):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: the agy RPC was consulted exactly once — for the live session.
        # Probing a candidate would mean activating it first, which must never
        # happen while somebody else is reading that slot.
        self.assertEqual(len(calls), 1)
        self.assertEqual(rc, 0)


class AgyAutoswitchVerifiedSwitchTests(_AutoswitchMixin):
    """With nothing holding the credential slot, candidates are measured.

    Only the live session answers quota questions, so measuring a saved profile
    means making it live for the length of one read. That is safe exactly while
    nothing else reads that slot — and the read must put back what it borrowed.
    """

    def setUp(self) -> None:
        super().setUp()
        reader = mock.patch.object(ga, "_slot_readers_running", return_value=False)
        reader.start()
        self.addCleanup(reader.stop)
        self.payloads: dict[str, ga.JsonDict] = {}

    def given_accounts(self, active: str, *others: str) -> None:
        """Like ``given_active``, but every profile gets tokens of its OWN.

        The credential slot holds the keyring form, which carries no id_token —
        so the token pair is the only thing in it that says who is live. With
        the shared placeholder tokens, a restored slot and a slot still holding
        the last probed candidate would look identical.
        """
        self.payloads = {
            name: _creds(
                f"sub-{name}",
                f"{name}@example.com",
                refresh_token=f"rt-{name}",
                access_token=f"at-{name}",
            )
            for name in (active, *others)
        }
        for name, payload in self.payloads.items():
            self.write_profile(name, payload)
        self.set_active(self.payloads[active])
        self.mark_current(active)

    def live_token(self) -> str | None:
        """The refresh token sitting in the credential slot right now."""
        return (self.active or {}).get("refresh_token")

    def answering(
        self, used_by_profile: dict[str, int], *, raises: set[str] = frozenset()
    ):
        """A fetch_usage that answers for whichever profile is currently live."""
        seen: list[str] = []

        def fetch(timeout: float = 15) -> gu.UsageSnapshot:
            token = self.live_token() or ""
            name = token.removeprefix("rt-")
            seen.append(name)
            if name in raises:
                raise RuntimeError(f"agy died probing {name}")
            return _quota(used_by_profile[name], email=f"{name}@example.com")

        return fetch, seen

    def test_a_profile_replaced_during_a_probe_cannot_use_the_outgoing_quota(self) -> None:
        self.given_accounts("work", "spare")

        def fetch(timeout):
            if self.live_token() == "rt-work":
                return _quota(100, email="work@example.com")
            self.write_profile("spare", _creds("new-id", "new@example.com"))
            return _quota(0, email="spare@example.com")

        with mock.patch.object(gu, "fetch_usage", side_effect=fetch):
            self.quiet(ga.cmd_autoswitch)
        self.assertEqual(self.live_token(), "rt-work")
        self.assertIsNone(ga._cached_used_pct("spare", ga._read_usage_cache()))

    def test_the_least_used_measured_candidate_wins_not_the_first_by_name(self) -> None:
        # Given: an exhausted active account and three alternatives whose real
        # usage runs opposite to their name order
        self.write_config(enabled=True)
        self.given_accounts("work", "aa-busy", "bb-free", "cc-half")
        fetch, seen = self.answering(
            {"work": 96, "aa-busy": 99, "bb-free": 40, "cc-half": 70}
        )

        # When: autoswitch runs with nothing holding the slot
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: every profile was measured, and the switch went to the emptiest
        # one — name order would have picked the 99% account
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(seen), ["aa-busy", "bb-free", "cc-half", "work"])
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "bb-free"
        )
        self.assertEqual(self.live_token(), "rt-bb-free")

    def test_a_verified_switch_needs_no_blind_opt_in(self) -> None:
        # Given: agy_blind_switch NOT opted into — nothing here is blind
        self.write_config(enabled=True, agy_blind_switch=False)
        self.given_accounts("work", "spare")
        fetch, _ = self.answering({"work": 96, "spare": 3})

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: a measured candidate is not a leap of faith, so it switches
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "spare"
        )

    def test_measuring_puts_the_active_credential_back(self) -> None:
        # Given: every alternative is over the threshold too, so no switch will
        # happen and the slot must end up holding what it started with
        self.write_config(enabled=True)
        self.given_accounts("work", "aa-full", "bb-full")
        fetch, _ = self.answering({"work": 96, "aa-full": 99, "bb-full": 97})

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: the borrowed slot is returned — not left on the last candidate
        # probed — and the report carries the real numbers rather than calling
        # the candidates unreadable
        self.assertEqual(rc, 0)
        self.assertEqual(self.live_token(), "rt-work")
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )
        report = ga._ANSI_RE.sub("", out + err)
        self.assertIn("bb-full 97%", report)
        self.assertIn("aa-full 99%", report)

    def test_the_slot_is_restored_even_when_a_probe_blows_up(self) -> None:
        # Given: reading the last candidate raises mid-probe, and no switch
        # follows to paper over a slot left behind
        self.write_config(enabled=True)
        self.given_accounts("work", "aa-full", "bb-broken")
        fetch, _ = self.answering(
            {"work": 96, "aa-full": 99, "bb-broken": 0}, raises={"bb-broken"}
        )

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: the exception did not leave the failed candidate live
        self.assertEqual(rc, 0)
        self.assertEqual(self.live_token(), "rt-work")
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_one_broken_probe_does_not_hide_a_good_candidate(self) -> None:
        # Given: one candidate cannot be read, another is nearly empty
        self.write_config(enabled=True)
        self.given_accounts("work", "aa-broken", "bb-free")
        fetch, _ = self.answering(
            {"work": 96, "aa-broken": 0, "bb-free": 5}, raises={"aa-broken"}
        )

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: the unreadable one is skipped, not fatal
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "bb-free"
        )
        self.assertEqual(self.live_token(), "rt-bb-free")

    def test_every_reading_is_cached_for_the_runs_that_cannot_probe(self) -> None:
        # Given: a run that measures everything
        self.write_config(enabled=True)
        self.given_accounts("work", "spare")
        fetch, _ = self.answering({"work": 96, "spare": 12})

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            self.quiet(ga.cmd_autoswitch)

        # Then: what it paid for is kept, so a later run holding no slot can
        # still rank candidates
        cache = json.loads((self.home / "usage-cache.json").read_text())
        self.assertEqual(cache["work"]["used"], 96)
        self.assertEqual(cache["spare"]["used"], 12)
        self.assertEqual(cache["spare"]["reset_time"], 2_000_000_000)


class AgyUsageCacheTests(_AutoswitchMixin):
    """The cache is what a run that may not probe ranks candidates by."""

    def setUp(self) -> None:
        super().setUp()
        reader = mock.patch.object(ga, "_slot_readers_running", return_value=True)
        reader.start()
        self.addCleanup(reader.stop)

    def test_reset_of_one_full_window_does_not_make_an_exhausted_spare_eligible(self) -> None:
        self.write_config(enabled=True, switch_when_used_pct=100, agy_blind_switch=True)
        self.given_active("work", "spare")
        now = int(time.time())
        full = gu.UsageSnapshot(
            UsageWindow(100, now + 10, 10080), None,
            UsageWindow(100, now + 3600, 10080), None,
            "spare@example.com", "Free", now, None,
        )
        with mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=full):
            ga._probe_saved_profile("spare", ga._read_active_auth_text())

        with mock.patch.object(time, "time", return_value=now + 20), \
                mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=_quota(100, email="work@example.com")):
            self.assertEqual(self.quiet(ga.cmd_autoswitch), 0)
        self.assertEqual((self.home / "accounts" / ".current-profile").read_text(encoding="utf-8"), "work")

    def test_active_probe_keeps_weekly_usage_after_session_reset(self) -> None:
        self.given_active("work")
        now = int(time.time())
        snapshot = gu.UsageSnapshot(
            UsageWindow(82, now + 3600, 10080), UsageWindow(100, now + 10, 300),
            None, None, "work@example.com", "Free", now, None,
        )
        with mock.patch.object(ga.gemini_usage, "fetch_usage", return_value=snapshot):
            self.quiet(ga.cmd_autoswitch)
        cache = ga._read_usage_cache()
        with mock.patch.object(time, "time", return_value=now + 10):
            self.assertEqual(ga._cached_used_pct("work", cache), 82)
        with mock.patch.object(time, "time", return_value=now + 3600):
            self.assertEqual(ga._cached_used_pct("work", cache), 0)

    def test_cached_usage_windows_reads_the_cache_without_activating_anything(
        self,
    ) -> None:
        # Given: a saved profile whose per-window reading is already cached
        self.given_active("work", "spare")
        ga._cache_snapshot("spare", _quota(95, email="spare@example.com"))

        def refuse(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("the quota-reset read must not touch the slot")

        # When: the quota-reset check asks for agy's windows
        with mock.patch.object(ga, "_write_cli_auth_text", side_effect=refuse):
            with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=refuse):
                windows = ga.cached_usage_windows()

        # Then: the cached windows come back, with no session activated and no
        # network call — which is what makes it safe to run on a timer
        self.assertEqual(sorted(windows["spare"]), ["gemini_session", "gemini_weekly"])
        self.assertEqual(windows["spare"]["gemini_session"].percentage, 95)
        self.assertEqual(windows["spare"]["gemini_session"].window_minutes, 300)
        # The live profile was never probed, so it has nothing cached to report.
        self.assertNotIn("work", windows)

    def test_legacy_summary_predating_a_profile_replacement_is_unknown(self) -> None:
        self.given_active("work", "spare")
        now = int(time.time())
        cache = {"spare": {"used": 0, "reset_time": now + 3600, "at": now - 60}}
        self.assertIsNone(ga._cached_used_pct("spare", cache))

    def test_a_reading_holds_until_its_window_resets(self) -> None:
        now = int(time.time())
        # Given/Then: a full account stays full until its window turns over,
        # and reads empty afterwards
        cache = {
            "still-full": {"used": 100, "reset_time": now + 3600, "at": now},
            "reset-since": {"used": 100, "reset_time": now - 1, "at": now - 7200},
            "no-reset-known": {"used": 42, "reset_time": None, "at": now},
            "junk": {"used": "lots"},
            "bool-is-not-a-percentage": {"used": True},
        }
        self.assertEqual(ga._cached_used_pct("still-full", cache), 100)
        self.assertEqual(ga._cached_used_pct("reset-since", cache), 0)
        self.assertEqual(ga._cached_used_pct("no-reset-known", cache), 42)
        self.assertIsNone(ga._cached_used_pct("junk", cache))
        self.assertIsNone(ga._cached_used_pct("bool-is-not-a-percentage", cache))
        self.assertIsNone(ga._cached_used_pct("never-seen", cache))

    def test_a_run_that_cannot_probe_ranks_by_the_last_reading(self) -> None:
        # Given: something holds the slot, and the cache remembers one busy and
        # one idle alternative
        self.write_config(enabled=True)
        self.given_active("work", "aa-busy", "bb-free")
        now = int(time.time())
        (self.home / "usage-cache.json").write_text(
            json.dumps(
                {
                    "aa-busy": {"used": 99, "reset_time": now + 3600, "at": now},
                    "bb-free": {"used": 10, "reset_time": now + 3600, "at": now},
                }
            ),
            encoding="utf-8",
        )
        calls: list[float] = []

        def fetch(timeout: float = 15) -> gu.UsageSnapshot:
            calls.append(timeout)
            return _quota(96, email="work@example.com")

        # When: autoswitch runs
        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: it switches to the one last seen with room, without activating
        # anything to find out — the active account was the only read
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "bb-free"
        )

    def test_a_cached_full_account_is_not_a_candidate_at_all(self) -> None:
        # Given: the only alternative was last seen full, with its window still
        # open, and blind switching opted in
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")
        now = int(time.time())
        (self.home / "usage-cache.json").write_text(
            json.dumps({"spare": {"used": 100, "reset_time": now + 3600, "at": now}}),
            encoding="utf-8",
        )

        # When: autoswitch runs
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96, email="work@example.com")
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: knowing it is full beats the blind guess that it might not be
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )
        self.assertIn("spare 100%", ga._ANSI_RE.sub("", out + err))


class AgyBlindSwitchGateTests(_AutoswitchMixin):
    """A candidate's quota cannot be checked in advance, so switching to one is
    a leap of faith — off unless the user opted in via ``agy_blind_switch``."""

    def setUp(self) -> None:
        super().setUp()
        # Blind selection only ever runs when something else holds the
        # credential slot — with nothing running, candidates are measured for
        # real (AgyAutoswitchVerifiedSwitchTests covers that path).
        reader = mock.patch.object(ga, "_slot_readers_running", return_value=True)
        reader.start()
        self.addCleanup(reader.stop)

    def test_switch_is_skipped_when_blind_switching_is_not_opted_into(self) -> None:
        # Given: default config (agy_blind_switch unset) and an exhausted active
        self.write_config(enabled=True)
        self.given_active("work", "spare", "backup")

        # When: autoswitch runs
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: it says why, and nothing moved
        self.assertEqual(rc, 0)
        self.assertIn("cannot verify candidate quota, skipping", out + err)
        self.assertIsNotNone(self.active)
        self.assertEqual((self.active or {})["refresh_token"], "rt-old")
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_explicit_false_also_skips(self) -> None:
        # Given: the opt-in explicitly declined
        self.write_config(enabled=True, agy_blind_switch=False)
        self.given_active("work", "spare")

        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        self.assertEqual(rc, 0)
        self.assertIn("cannot verify candidate quota, skipping", out + err)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_a_hand_edited_string_true_does_not_opt_in(self) -> None:
        # Given: `agy_blind_switch` hand-edited to the STRING "true" — valid
        # JSON and truthy to bool(). Opting into an unverifiable switch must
        # take a real JSON `true`, nothing looser (the `config set` CLI can
        # only ever write a real bool; a text editor can write this).
        self.write_config(enabled=True, agy_blind_switch="true")
        self.given_active("work", "spare", "backup")

        # When: autoswitch runs against an exhausted active account
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: the gate fails CLOSED — nothing moved
        self.assertEqual(rc, 0)
        self.assertIn("cannot verify candidate quota, skipping", out + err)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_opted_in_switch_happens_and_says_the_target_was_unverified(self) -> None:
        # Given: the user opted into blind switching
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare", "backup")

        # When: autoswitch runs against an exhausted active account
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: it moves to the first candidate and is explicit that the
        # target's own quota was never checked.
        self.assertEqual(rc, 0)
        report = ga._ANSI_RE.sub("", out + err)
        self.assertIn("backup", report)
        self.assertIn("NOT verified", report)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "backup"
        )
        self.assertEqual((self.active or {})["refresh_token"], "rt-old")

    def test_below_threshold_leaves_the_active_account_alone(self) -> None:
        # Given: plenty of quota left, and blind switching allowed
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")

        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(12)
        ):
            rc = self.quiet(ga.cmd_autoswitch)

        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_windows_usage_limitation_is_reported_without_crashing(self) -> None:
        # Given: the real fetch_usage on a platform it cannot inspect
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")

        # When: autoswitch is handed what the real fetch_usage returns there.
        # The os.name patch is scoped to that call alone — it is the process
        # -wide os.name, and pathlib reads it too.
        with mock.patch.object(gu.os, "name", "nt"):
            on_windows = gu.fetch_usage()
        self.assertEqual(
            on_windows.error, "agy usage inspection requires macOS or Linux"
        )
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=on_windows
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: the limitation is stated, and nothing was switched on a guess
        self.assertEqual(rc, 0)
        self.assertIn("agy usage inspection requires macOS or Linux", out + err)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def test_main_routes_the_autoswitch_subcommand(self) -> None:
        # Given: `agy-accounts autoswitch` with the credential store reachable
        # (main gates on go_keyring_available, absent on bare Linux CI)
        with (
            mock.patch.object(ga, "go_keyring_available", return_value=(True, "")),
            mock.patch.object(ga, "cmd_autoswitch", return_value=0) as command,
        ):
            rc = self.quiet(ga.main, ["autoswitch"])

        # Then: it reaches cmd_autoswitch rather than the unknown-command path
        self.assertEqual(rc, 0)
        command.assert_called_once_with()

    def test_a_quoted_string_does_not_count_as_opting_in(self) -> None:
        # Given: a hand-edited config where the opt-in was written as a JSON
        # *string*. bool("false") is True in Python, so a plain truthiness
        # check would silently enable the risky path it is meant to gate.
        self.write_config(enabled=True, agy_blind_switch="false")
        self.given_active("work", "spare", "backup")

        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: it stays closed — only a real JSON `true` opts in
        self.assertEqual(rc, 0)
        self.assertIn("cannot verify candidate quota, skipping", out + err)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )

    def _given_unusable_neighbours(self) -> None:
        """The active profile plus three candidates that cannot help it.

        Blind mode has no quota to rank by, so it takes candidates in name
        order — and these three all sort ahead of any well-formed alternative.
        """
        self.given_active("work")
        # A misfiled foreign credential (this is what a stray grok profile in
        # the antigravity store looks like): no keyring secret, so it can never
        # become the live session.
        self.write_profile("aa-foreign", {"https://auth.x.ai::abc": {"token": "t"}})
        # Live for one request, then dead: no refresh token to renew with.
        creds = _creds("sub-bb", "bb@example.com")
        del creds["refresh_token"]
        self.write_profile("bb-norefresh", creds)
        # A second profile of the SAME Google account as the exhausted one —
        # switching to it lands on the very quota being escaped.
        self.write_profile("cc-twin", _creds("sub-work", "work@example.com"))

    def test_a_blind_switch_skips_every_candidate_that_cannot_help(self) -> None:
        # Given: blind switching allowed, an exhausted active account, and a
        # usable alternative sorting *behind* three unusable ones
        self.write_config(enabled=True, agy_blind_switch=True)
        self._given_unusable_neighbours()
        dd_creds = _creds("sub-dd", "dd@example.com")
        self.write_profile("dd-good", dd_creds)

        # When: autoswitch runs
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc = self.quiet(ga.cmd_autoswitch)

        # Then: name order does not hand the switch to a profile that cannot
        # take over — the one real alternative goes live
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "dd-good"
        )
        self.assertEqual((self.active or {})["id_token"], dd_creds["id_token"])

    def test_all_candidates_unusable_says_so_instead_of_the_opt_in_hint(self) -> None:
        # Given: blind switching already on, and every alternative unusable
        self.write_config(enabled=True, agy_blind_switch=True)
        self._given_unusable_neighbours()

        # When: autoswitch runs
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ):
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: nothing moved, and the advice is not "turn on the setting you
        # already turned on"
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "work"
        )
        self.assertIn("unusable", out + err)
        self.assertNotIn("agy_blind_switch", out + err)

    def test_target_deleted_mid_run_never_falls_back_to_the_listing_scan(self) -> None:
        # Given: blind switching allowed, and the chosen target profile
        # ("backup" — first in name order) is deleted during the (up to 8s)
        # live quota fetch, i.e. after the profile list was globbed but before
        # the switch is attempted.
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare", "backup")

        def fetch(timeout: float = 15) -> gu.UsageSnapshot:
            (self.home / "accounts" / "backup.json").unlink()
            return _quota(96)

        # cmd_list activates EVERY saved profile in turn to read its quota —
        # the exact keychain hijack this command exists to avoid. cmd_switch
        # falls through to it when the profile file is missing, so autoswitch
        # must never reach that branch.
        with (
            mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch),
            mock.patch.object(ga, "cmd_list") as listing,
        ):
            rc = self.quiet(ga.cmd_autoswitch)

        listing.assert_not_called()
        # And: the vanished target does not end the run — the next candidate in
        # order takes over, so one dead profile cannot strand the user on an
        # exhausted account.
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "spare"
        )
        self.assertEqual(rc, 0)


class AgyAutoswitchKeychainSafetyTests(unittest.TestCase):
    """The safety-critical one.

    ``cmd_list`` reads every profile's quota by writing each candidate's auth
    into the single shared keychain slot the live agy process reads, restoring
    afterwards. An unattended autoswitch doing that could corrupt an in-flight
    request on the user's real session — so candidate selection must never
    reach the keychain at all.

    Deliberately does NOT use ``_HomeMixin``: it leaves the real keychain
    helpers in place and intercepts only ``subprocess``, so a candidate probe
    would show up here as an ``add-generic-password`` rather than being hidden
    behind a stubbed-out helper.
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "antigravity"
        (self.home / "accounts").mkdir(parents=True)
        env = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_HOME": str(self.home),
                "AI_ACCOUNTS_CONFIG_JSON": str(self.home / "config.json"),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("ANTIGRAVITY_ACCOUNT_DIR", None)
        os.environ.pop("ANTIGRAVITY_OAUTH_JSON", None)
        (self.home / "config.json").write_text(
            json.dumps({"enabled": True, "notify": "none"}), encoding="utf-8"
        )

    def _profile(self, name: str) -> ga.JsonDict:
        payload = _creds(f"sub-{name}", f"{name}@example.com", refresh_token=f"rt-{name}")
        (self.home / "accounts" / f"{name}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        return payload

    def test_candidate_selection_never_mutates_the_shared_keychain_slot(self) -> None:
        # Given: an exhausted active account and two saved alternatives, with
        # the real keychain helpers wired to a captured `security` binary
        active = self._profile("work")
        self._profile("spare")
        self._profile("backup")
        (self.home / "accounts" / ".current-profile").write_text(
            "work", encoding="utf-8"
        )
        live_secret = ga._keyring_secret_from_auth(active)
        self.assertIsNotNone(live_secret)
        calls: list[list[str]] = []

        def run(cmd, *args, **kwargs):
            calls.append([str(part) for part in cmd])
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=live_secret, stderr=""
            )

        fetches: list[float] = []

        def fetch(timeout: float = 15) -> gu.UsageSnapshot:
            fetches.append(timeout)
            return _quota(97)

        # When: autoswitch runs with blind switching NOT opted into.
        # IS_MACOS is pinned so every platform takes the `security` go-keyring
        # branch this test captures (the ctypes/secret-tool branches would
        # bypass the subprocess mock and read the host credential store).
        with (
            mock.patch.object(u, "IS_MACOS", True),
            mock.patch.object(ga.subprocess, "run", side_effect=run),
            mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=fetch),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            rc = ga.cmd_autoswitch()
        self.assertEqual(rc, 0)

        # Then: `security` was never asked to write or delete anything.
        mutations = [
            call
            for call in calls
            if call[:1] == ["security"] and call[1] != "find-generic-password"
        ]
        self.assertEqual(mutations, [])

        # And no candidate's credential was ever handed to `security` at all.
        arguments = [argument for call in calls for argument in call]
        for candidate in ("spare", "backup"):
            secret = ga._keyring_secret_from_auth(
                json.loads(
                    (self.home / "accounts" / f"{candidate}.json").read_text(
                        encoding="utf-8"
                    )
                )
            )
            self.assertNotIn(secret, arguments)

        # And the quota RPC ran once — for the live session only.
        self.assertEqual(len(fetches), 1)


class AgySlotReaderTests(unittest.TestCase):
    """Whether it is safe to borrow the credential slot for a quota read.

    Its own class, with no pinned answer: every other autoswitch test pins this
    to pick a path, so the real check needs somewhere to be exercised.
    """

    def test_a_running_agy_counts_as_a_reader(self) -> None:
        # Given: a process query answering "no IDE", then "an agy is up"
        seen: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen.append(list(cmd))
            # 1st query: the IDE, no match. 2nd: agy, a match.
            return subprocess.CompletedProcess(
                args=cmd, returncode=0 if len(seen) == 2 else 1
            )

        # When/Then: the agy process alone makes borrowing the slot unsafe
        with (
            mock.patch.object(ga, "have", return_value=True),
            mock.patch.object(ga.subprocess, "run", side_effect=fake_run),
        ):
            self.assertTrue(ga._slot_readers_running())
        self.assertIn(["pgrep", "-x", "agy"], seen)
        # And: only ever pgrep — this check reads the process table, never
        # signals anything
        self.assertEqual({call[0] for call in seen}, {"pgrep"})

    def test_nothing_running_means_the_slot_can_be_borrowed(self) -> None:
        with (
            mock.patch.object(ga, "have", return_value=True),
            mock.patch.object(
                ga.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(args=[], returncode=1),
            ),
        ):
            self.assertFalse(ga._slot_readers_running())

    def test_no_way_to_look_assumes_a_reader(self) -> None:
        # Given: no pgrep to ask with — a probe must not go ahead on a guess
        with mock.patch.object(ga, "have", return_value=False):
            self.assertTrue(ga._slot_readers_running())

    def test_a_failing_process_query_assumes_a_reader(self) -> None:
        with (
            mock.patch.object(ga, "have", return_value=True),
            mock.patch.object(ga.subprocess, "run", side_effect=OSError("no fork")),
        ):
            self.assertTrue(ga._slot_readers_running())


class AgyLiveUsedPctTests(unittest.TestCase):
    """The worst window decides — an account is throttled the moment any one
    of its quota windows runs out."""

    def test_the_fullest_window_wins_even_when_the_others_are_idle(self) -> None:
        snapshot = gu.UsageSnapshot(
            UsageWindow(20, None, 10080),   # weekly: plenty left
            UsageWindow(96, None, 300),     # 5h session: exhausted
            UsageWindow(3, None, 10080),
            None,
            "user@example.com",
            "Free",
            2_000_000_000,
            None,
        )
        self.assertEqual(ga._live_used_pct(snapshot), 96)

    def test_no_readable_window_is_unknown_rather_than_zero(self) -> None:
        # None must not collapse to 0% — "unknown" and "plenty left" are
        # different answers, and only one of them is safe to act on.
        empty = gu.UsageSnapshot(
            None, None, None, None, None, None, None, "agy unavailable"
        )
        self.assertIsNone(ga._live_used_pct(empty))



class AgyAutoswitchRestartTests(_AutoswitchMixin):
    """After a blind switch, the session is handed over via the restart ladder.

    The Antigravity IDE re-writes the keyring instantly and has no programmatic
    resume, so its presence forces the manual-restart rung
    (docs/autoswitch-hot-reload-spike.md, agy section, footnote 2).
    """

    def setUp(self) -> None:
        super().setUp()
        # A blind switch means something is holding the credential slot; pinned
        # so the process queries counted below are the ladder's own.
        reader = mock.patch.object(ga, "_slot_readers_running", return_value=True)
        reader.start()
        self.addCleanup(reader.stop)

    def _autoswitch_on_a_tty(self, fake_run) -> tuple[int, str]:
        """cmd_autoswitch with a stdout that is a terminal, capturing spawns."""
        out, err = _TtyStringIO(), io.StringIO()
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ), mock.patch.object(ga.subprocess, "run", side_effect=fake_run), \
                redirect_stdout(out), redirect_stderr(err):
            rc = ga.cmd_autoswitch()
        return rc, ga._ANSI_RE.sub("", out.getvalue() + err.getvalue())

    def test_an_interactive_switch_resumes_the_session_in_a_new_agy_process(self):
        # Given: blind switching opted into, an exhausted active account, a
        # terminal to restart into, and no Antigravity IDE in the way
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")
        spawned: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            spawned.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        # When: autoswitch runs
        with mock.patch.object(ga, "_antigravity_ide_running", return_value=False), \
                mock.patch.object(ga, "have", return_value=True):
            rc, report = self._autoswitch_on_a_tty(fake_run)

        # Then: exactly one NEW agy session was started to continue the last
        # conversation — nothing was signalled, killed or restarted
        self.assertEqual(rc, 0)
        self.assertEqual(spawned, [["agy", "--continue"]])
        self.assertEqual(
            (self.home / "accounts" / ".current-profile").read_text(), "spare"
        )

    def test_a_switch_with_the_antigravity_ide_running_never_spawns_a_resume(self):
        # Given: the same switch, but an Antigravity IDE process is up — it
        # would re-write the keyring underneath any resumed CLI session
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")
        spawned: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            spawned.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        # When: autoswitch runs on a terminal
        with mock.patch.object(ga, "_antigravity_ide_running", return_value=True), \
                mock.patch.object(ga, "have", return_value=True):
            rc, report = self._autoswitch_on_a_tty(fake_run)

        # Then: the ladder degrades to manual-restart — nothing spawned, the
        # switch still succeeds, and the user is told to restart by hand
        self.assertEqual(rc, 0)
        self.assertEqual(spawned, [])
        self.assertIn("restart your session", report)

    def test_an_unattended_switch_spawns_nothing_and_never_scans_processes(self):
        # Given: the same switch with nothing attached to a terminal
        self.write_config(enabled=True, agy_blind_switch=True)
        self.given_active("work", "spare")

        # When: autoswitch runs (capture's plain StringIO is not a tty)
        with mock.patch.object(
            ga.gemini_usage, "fetch_usage", return_value=_quota(96)
        ), mock.patch.object(ga, "_antigravity_ide_running") as ide, \
                mock.patch.object(ga.subprocess, "run") as spawn:
            rc, out, err = self.capture(ga.cmd_autoswitch)

        # Then: a background poll spawns NOTHING — not even the process scan,
        # which cannot change an already-manual outcome — and says so in words
        self.assertEqual(rc, 0)
        spawn.assert_not_called()
        ide.assert_not_called()
        self.assertIn("restart your session", ga._ANSI_RE.sub("", out + err))

    def test_the_ide_check_only_reads_the_process_table_and_fails_closed(self):
        # Given: a process query that reports a match, then no match
        seen: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=len(seen) - 1)

        # When/Then: a match means the IDE is up, no match means it is not
        with mock.patch.object(ga, "have", return_value=True), \
                mock.patch.object(ga.subprocess, "run", side_effect=fake_run):
            self.assertTrue(ga._antigravity_ide_running())
            self.assertFalse(ga._antigravity_ide_running())

        # And: the query only ever READS the process table — pgrep, never
        # pkill/kill, and no signal flag
        self.assertTrue(seen)
        for cmd in seen:
            self.assertEqual(cmd[0], "pgrep")
            self.assertNotIn("-9", cmd)

        # And: with no way to look, it assumes the IDE is up (fail closed)
        with mock.patch.object(ga, "have", return_value=False), \
                mock.patch.object(ga.subprocess, "run") as spawn:
            self.assertTrue(ga._antigravity_ide_running())
        spawn.assert_not_called()


class AgyClientCredentialTests(unittest.TestCase):
    """Resolution order: env vars → Antigravity.app bundle → None (CLI fallback)."""

    def setUp(self) -> None:
        ga._client_credentials.cache_clear()
        self.addCleanup(ga._client_credentials.cache_clear)

    def test_env_vars_win_and_skip_the_bundle_scan(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_OAUTH_CLIENT_ID": "1-aaaaaaaaaaaaaaaaaaaaaa.apps.googleusercontent.com",
                "ANTIGRAVITY_OAUTH_CLIENT_SECRET": "GOCSPX-envplaceholdersecret0001",
            },
            clear=False,
        ), mock.patch.object(ga, "_antigravity_app_paths") as paths:
            self.assertEqual(
                ga._client_credentials(),
                (
                    "1-aaaaaaaaaaaaaaaaaaaaaa.apps.googleusercontent.com",
                    "GOCSPX-envplaceholdersecret0001",
                ),
            )
        paths.assert_not_called()

    def test_bundle_regex_finds_both_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Antigravity.app"
            main_js = app / ga._APP_MAIN_JS
            main_js.parent.mkdir(parents=True)
            main_js.write_text(
                'const a="2-bbbbbbbbbbbbbbbbbbbbbb.apps.googleusercontent.com",'
                'b="GOCSPX-bundleplaceholdersecret02";',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                ga, "_antigravity_app_paths", return_value=(app,)
            ):
                self.assertEqual(
                    ga._client_credentials(),
                    (
                        "2-bbbbbbbbbbbbbbbbbbbbbb.apps.googleusercontent.com",
                        "GOCSPX-bundleplaceholdersecret02",
                    ),
                )

    def test_missing_app_resolves_to_none_instead_of_crashing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            ga, "_antigravity_app_paths", return_value=(Path("/nope/Antigravity.app"),)
        ):
            self.assertIsNone(ga._client_credentials())


class AgyErrorClassificationTests(unittest.TestCase):
    def test_invalid_grant_is_revoked_whatever_the_status(self) -> None:
        message = ga._http_error_message(400, '{"error":"invalid_grant"}')
        self.assertTrue(ga._is_revoked_error(message))

    def test_other_400s_are_transient(self) -> None:
        self.assertFalse(
            ga._is_revoked_error(ga._http_error_message(400, '{"error":"invalid_client"}'))
        )
        self.assertFalse(ga._is_revoked_error(ga._http_error_message(500, "boom")))
        self.assertFalse(ga._is_revoked_error("network error: timed out"))

    def test_expiry_skew_is_five_minutes_not_a_day(self) -> None:
        self.assertEqual(ga._REFRESH_SKEW_SECONDS, 300)
        now = int(time.time())
        self.assertFalse(ga._token_expired_or_soon({"expires_epoch": now + 3600}))
        self.assertTrue(ga._token_expired_or_soon({"expires_epoch": now + 60}))
        self.assertTrue(ga._token_expired_or_soon({"expires_epoch": now - 60}))
        self.assertFalse(ga._token_expired_or_soon({"expires_epoch": None}))


class AgyDirectRefreshTests(_HomeMixin):
    """The direct Google path, with the token endpoint mocked — never a real POST."""

    def enable(self, response: object) -> mock.MagicMock:
        creds = mock.patch.object(
            ga,
            "_client_credentials",
            return_value=(
                "3-cccccccccccccccccccccc.apps.googleusercontent.com",
                "GOCSPX-testplaceholdersecret003",
            ),
        )
        creds.start()
        self.addCleanup(creds.stop)
        post = mock.patch.object(ga, "oauth_token_refresh", return_value=response)
        handle = post.start()
        self.addCleanup(post.stop)
        return handle

    def test_refresh_writes_new_token_and_recomputed_ms_expiry(self) -> None:
        profile = self.write_profile(
            "work", _creds("sub-w", "user@example.com", access_token="at-stale")
        )
        post = self.enable(({"access_token": "at-fresh", "expires_in": 3600}, None))
        with mock.patch.object(ga.gemini_usage, "fetch_usage") as spawn:
            self.assertEqual(self.quiet(ga.cmd_refresh, "work"), 0)
        spawn.assert_not_called()  # no agy subprocess on the fast path

        saved = ga._load_profile(profile)
        self.assertEqual(saved["access_token"], "at-fresh")
        self.assertEqual(saved["refresh_token"], "rt-old")  # Google never rotates it
        self.assertAlmostEqual(
            saved["expiry_date"] / 1000, time.time() + 3600, delta=5
        )
        # The POST is form-encoded and carries the four required fields.
        self.assertTrue(post.call_args.kwargs["form_encoded"])
        self.assertEqual(
            set(post.call_args.args[1]),
            {"client_id", "client_secret", "refresh_token", "grant_type"},
        )

    def test_revoked_token_reports_relogin_and_never_spawns_agy(self) -> None:
        self.write_profile("work", _creds("sub-w", "user@example.com"))
        self.enable((None, "revoked: refresh token rejected (invalid_grant)"))
        with mock.patch.object(ga.gemini_usage, "fetch_usage") as spawn:
            code, _, error = self.capture(ga.cmd_refresh, "work")
        self.assertEqual(code, 1)
        self.assertIn("login-switch work", error)
        spawn.assert_not_called()

    def test_transient_failure_falls_back_to_the_agy_path(self) -> None:
        profile = self.write_profile(
            "work", _creds("sub-w", "user@example.com", access_token="at-stale")
        )
        self.enable((None, "network error: timed out"))

        def refresh(*_args, **_kwargs) -> gu.UsageSnapshot:
            if self.active is None:
                self.fail("expected activated profile")
            self.active["access_token"] = "at-via-agy"
            return _usage(email="user@example.com")

        with mock.patch.object(ga.gemini_usage, "fetch_usage", side_effect=refresh):
            self.assertEqual(self.quiet(ga.cmd_refresh, "work"), 0)
        self.assertEqual(ga._load_profile(profile)["access_token"], "at-via-agy")

    def test_active_profile_refresh_updates_the_keyring_blob_too(self) -> None:
        auth = _creds("sub-w", "user@example.com", access_token="at-stale")
        profile = self.write_profile("work", auth)
        self.set_active(auth)
        self.mark_current("work")
        self.enable(({"access_token": "at-fresh", "expires_in": 3600}, None))
        self.assertEqual(self.quiet(ga.cmd_refresh, "work"), 0)

        self.assertEqual(ga._load_profile(profile)["access_token"], "at-fresh")
        if self.active is None:
            self.fail("expected a live session")
        self.assertEqual(self.active["access_token"], "at-fresh")
        # Round-tripping through the keyring encoding keeps the ms expiry intact.
        secret = ga._keyring_secret_from_auth(self.active)
        self.assertIsNotNone(secret)
        decoded = ga._auth_from_keyring_secret(secret or "")
        self.assertIsNotNone(decoded)
        self.assertAlmostEqual(
            (decoded or {})["expiry_date"] / 1000, time.time() + 3600, delta=5
        )

    def test_active_auth_refresh_syncs_back_without_agy(self) -> None:
        auth = _creds("sub-w", "user@example.com", access_token="at-stale")
        profile = self.write_profile("work", auth)
        self.set_active(auth)
        self.mark_current("work")
        self.enable(({"access_token": "at-fresh", "expires_in": 3600}, None))
        with mock.patch.object(ga.gemini_usage, "fetch_usage") as spawn:
            self.assertEqual(self.quiet(ga.cmd_refresh, None), 0)
        spawn.assert_not_called()
        self.assertEqual(ga._load_profile(profile)["access_token"], "at-fresh")

    def test_switch_self_heals_an_expired_snapshot(self) -> None:
        profile = self.write_profile(
            "work",
            _creds(
                "sub-w", "user@example.com", access_token="at-dead", expires_in_ms=-60_000
            ),
        )
        self.enable(({"access_token": "at-fresh", "expires_in": 3600}, None))
        self.assertEqual(self.quiet(ga.cmd_switch, "work"), 0)
        self.assertEqual(ga._load_profile(profile)["access_token"], "at-fresh")
        if self.active is None:
            self.fail("expected a live session")
        self.assertEqual(self.active["access_token"], "at-fresh")

    def test_switch_leaves_a_healthy_token_untouched(self) -> None:
        self.write_profile("work", _creds("sub-w", "user@example.com"))
        post = self.enable(({"access_token": "at-fresh", "expires_in": 3600}, None))
        self.assertEqual(self.quiet(ga.cmd_switch, "work"), 0)
        post.assert_not_called()

    def test_switch_onto_a_revoked_profile_refuses_to_replace_live_login(self) -> None:
        self.write_profile(
            "work",
            _creds(
                "sub-w", "user@example.com", access_token="at-dead", expires_in_ms=-60_000
            ),
        )
        self.enable((None, "revoked: refresh token rejected (invalid_grant)"))
        code, output, error = self.capture(ga.cmd_switch, "work")
        self.assertEqual(code, 1)
        self.assertIn("login-switch work", ga._ANSI_RE.sub("", output + error))
        self.assertIsNone(self.active)


if __name__ == "__main__":
    unittest.main()
