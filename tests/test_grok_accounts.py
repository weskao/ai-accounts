from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from ai_accounts import autoswitch as aw
from ai_accounts import grok_accounts as ga
from ai_accounts import grok_usage as gu
from ai_accounts import profile_secrets as ps
from ai_accounts._present import _ANSI_RE
from ai_accounts.usage_format import UsageWindow


def _auth(
    email: str = "person@example.test", principal: str = "principal-1"
) -> ga.JsonDict:
    return {
        "https://auth.x.ai::client": {
            "auth_mode": "oidc",
            "email": email,
            "first_name": "Person",
            "principal_id": principal,
            "principal_type": "User",
            "team_id": "team-1",
            "create_time": "2030-01-01T03:04:05Z",
            "expires_at": "2030-01-02T03:04:05Z",
            "coding_data_retention_opt_out": True,
            "refresh_token": "secret-refresh-token",
            "key": "secret-access-token",
        }
    }


class GrokAccountsTests(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory[str] | None = None
    home: Path = Path()
    grok_home: Path = Path()
    account_dir: Path = Path()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.grok_home = self.home / ".grok"
        self.account_dir = self.home / ".ai-accounts" / "grok" / "accounts"
        environment = mock.patch.dict(
            os.environ,
            {
                "GROK_HOME": str(self.grok_home),
                "GROK_ACCOUNT_DIR": str(self.account_dir),
            },
            clear=False,
        )
        environment.start()
        self.addCleanup(environment.stop)
        # list/usage hit the CLI-proxy billing API; keep unit tests offline
        # unless a case installs its own snapshot.
        usage = mock.patch.object(gu, "fetch_usage", return_value=gu.empty_usage())
        usage.start()
        self.addCleanup(usage.stop)

    def test_expired_target_refresh_failure_does_not_displace_active_login(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth("old@example.test", "old")))
        target = _auth("new@example.test", "new")
        target["https://auth.x.ai::client"]["expires_at"] = "2020-01-01T00:00:00Z"
        self.assertTrue(ga._write_json(self.account_dir / "new.json", target))
        with mock.patch.object(ga, "_direct_refresh", return_value=(None, "network timeout")):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ga.cmd_switch("new"), 1)
        self.assertEqual(ga._claims(ga._read_json(ga._auth_file()))["email"], "old@example.test")

    def test_expired_target_preflight_refreshes_before_live_write(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth("old@example.test", "old")))
        target = _auth("new@example.test", "new")
        target["https://auth.x.ai::client"]["expires_at"] = "2020-01-01T00:00:00Z"
        self.assertTrue(ga._write_json(self.account_dir / "new.json", target))
        observed = []
        def refresh(payload):
            observed.append(ga._claims(ga._read_json(ga._auth_file()))["email"])
            updated = json.loads(json.dumps(payload))
            updated["https://auth.x.ai::client"]["key"] = "fresh"
            updated["https://auth.x.ai::client"]["expires_at"] = "2035-01-01T00:00:00Z"
            return updated, None
        with mock.patch.object(ga, "_direct_refresh", side_effect=refresh):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(ga.cmd_switch("new"), 0)
        self.assertEqual(observed, ["old@example.test"])
        self.assertEqual(ga._record(ga._read_json(ga._auth_file()))["key"], "fresh")

    def test_profile_name_rejects_control_characters(self) -> None:
        # Profile names with newlines or other control chars (ord < 0x20 or 0x7f) are rejected
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertIsNone(ga._profile_file("personal\nwork"))
        self.assertIn("invalid characters", _ANSI_RE.sub("", err.getvalue()))

        # DEL (0x7f) is also rejected
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertIsNone(ga._profile_file("personal\x7fwork"))
        self.assertIn("invalid characters", _ANSI_RE.sub("", err.getvalue()))

    def test_save_switch_and_sync_manage_real_auth_shape(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(ga.cmd_save("personal"), 0)
        self.assertTrue((self.account_dir / "personal.json").is_file())

        self.assertTrue(
            ga._write_json(ga._auth_file(), _auth("work@example.test", "principal-2"))
        )
        with redirect_stdout(io.StringIO()):
            self.assertEqual(ga.cmd_switch("personal"), 0)
            self.assertEqual(ga.cmd_sync(), 0)

        self.assertEqual(
            ga._claims(ga._read_json(ga._auth_file()))["email"], "person@example.test"
        )
        self.assertEqual(
            (self.account_dir / ".current-profile").read_text(), "personal"
        )

    def test_switch_keeps_backup_in_ai_accounts_store(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth("old@example.test", "old")))
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))

        with redirect_stdout(io.StringIO()):
            self.assertEqual(ga.cmd_switch("personal"), 0)

        backed_up = ps.read_backup("grok")
        assert backed_up is not None
        self.assertEqual(
            json.loads(backed_up)["https://auth.x.ai::client"]["email"], "old@example.test"
        )
        self.assertFalse(list((self.account_dir.parent / "backups").glob("auth.backup-*.json")))
        self.assertFalse(list(self.grok_home.glob("auth.backup-*.json")))

    def test_list_marks_other_profile_of_the_active_account_same_acct(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "again.json", _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "work.json", _auth("user2@example.com", "principal-2")))
        (self.account_dir / ".current-profile").write_text("personal", encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.cmd_list(), 0)
        lines = _ANSI_RE.sub("", output.getvalue()).splitlines()
        self.assertIn("ACTIVE", next(line for line in lines if "personal" in line))
        self.assertIn("SAME ACCT", next(line for line in lines if "again" in line))
        self.assertNotIn("SAME ACCT", next(line for line in lines if "work" in line))

    def test_usage_shows_only_active_profile(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        self.assertTrue(
            ga._write_json(
                self.account_dir / "work.json",
                _auth("work@example.test", "principal-2"),
            )
        )
        (self.account_dir / ".current-profile").write_text("personal", encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.cmd_list(only_active=True), 0)
        text = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("Current Grok account", text)
        self.assertEqual(text.count("ACTIVE"), 1)
        self.assertIn("personal", text)
        self.assertNotIn("work", text)

    def test_usage_reports_when_no_active_profile(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "saved.json", _auth()))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(ga.cmd_list(only_active=True), 0)
        self.assertNotIn("PROFILE", _ANSI_RE.sub("", out.getvalue()))  # no table
        self.assertIn("No active Grok account", _ANSI_RE.sub("", err.getvalue()))

    def test_list_json_round_trips_profile_with_no_quota_api(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        (self.account_dir / ".current-profile").write_text("personal", encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.main(["list", "--json"]), 0)
        text = output.getvalue()
        self.assertNotIn("\033[", text)  # no ANSI in --json output
        self.assertEqual(
            json.loads(text),
            [{"name": "personal", "active": True, "usage": None, "no_quota_api": True}],
        )

    def test_list_replaces_type_user_with_supergrok_plan_and_usage(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        snapshot = gu.UsageSnapshot(
            weekly=UsageWindow(percentage=12, reset_time=1894060800, window_minutes=10080),
            build=UsageWindow(percentage=12, reset_time=1894060800, window_minutes=10080),
            plan="SuperGrok",
            subscription_tier="GrokPro",
            refreshed_at=1700000000,
            error=None,
        )
        output = io.StringIO()
        with mock.patch.object(gu, "fetch_usage", return_value=snapshot):
            with redirect_stdout(output):
                self.assertEqual(ga.cmd_list(), 0)
        text = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("PLAN", text)
        self.assertIn("SuperGrok", text)
        self.assertIn("1W USED", text)
        self.assertIn("BUILD USED", text)
        self.assertNotIn("TYPE", text)
        self.assertNotRegex(text, r"\bTYPE\b.*\bUser\b")
        # principal_type "User" is no longer a table cell
        self.assertNotRegex(text, r"│ User │")

    def test_list_omits_the_refreshable_expiry_column(self) -> None:
        # Every OAuth row said "refreshable", and an idle profile's access
        # token is normally past its hour. The table column carried neither
        # a difference nor an alarm switch cannot already heal. `who` keeps
        # the session word and the live access-token clock.
        soon = _auth()
        soon["https://auth.x.ai::client"]["expires_at"] = (
            ga.datetime.now(ga.timezone.utc) + ga.timedelta(minutes=30)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        claims = ga._claims(soon)
        self.assertTrue(claims["refreshable"])
        text, color = ga._expiry_status(claims)
        self.assertEqual(text, "<1h")
        self.assertEqual(color, ga.YELLOW)

        self.assertTrue(ga._write_json(self.account_dir / "personal.json", soon))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.cmd_list(fetch_usage=False), 0)
        listing = _ANSI_RE.sub("", output.getvalue())
        self.assertNotIn("EXPIRES", listing)
        self.assertNotIn("refreshable", listing)
        self.assertNotIn("<1h", listing)

        detail = _ANSI_RE.sub("", "\n".join(ga._claims_lines(claims, self.account_dir / "personal.json")))
        self.assertIn("refreshable", detail)
        self.assertIn("<1h", detail)

    def test_list_json_includes_plan_and_weekly_usage(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        (self.account_dir / ".current-profile").write_text("personal", encoding="utf-8")
        snapshot = gu.UsageSnapshot(
            weekly=UsageWindow(percentage=12, reset_time=1894060800, window_minutes=10080),
            build=UsageWindow(percentage=12, reset_time=1894060800, window_minutes=10080),
            plan="SuperGrok",
            subscription_tier="GrokPro",
            refreshed_at=1700000000,
            error=None,
        )
        output = io.StringIO()
        with mock.patch.object(gu, "fetch_usage", return_value=snapshot):
            with redirect_stdout(output):
                self.assertEqual(ga.main(["list", "--json"]), 0)
        text = output.getvalue()
        self.assertNotIn("\033[", text)
        self.assertEqual(
            json.loads(text),
            [
                {
                    "name": "personal",
                    "active": True,
                    "plan": "SuperGrok",
                    "usage": {
                        "weekly": {
                            "percent": 12,
                            "remaining_percent": 88,
                            "reset_time": 1894060800,
                            "window_minutes": 10080,
                        },
                        "build": {
                            "percent": 12,
                            "remaining_percent": 88,
                            "reset_time": 1894060800,
                            "window_minutes": 10080,
                        },
                        "plan": "SuperGrok",
                        "subscription_tier": "GrokPro",
                        "refreshed_at": 1700000000,
                        "error": None,
                    },
                    "no_quota_api": False,
                }
            ],
        )

    def test_list_json_degrades_when_quota_endpoint_fails(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        failed = gu.UsageSnapshot(None, None, None, None, None, "HTTP 404 from usage endpoint")
        output = io.StringIO()
        with mock.patch.object(gu, "fetch_usage", return_value=failed):
            with redirect_stdout(output):
                self.assertEqual(ga.main(["list", "--json"]), 0)
        self.assertEqual(
            json.loads(output.getvalue()),
            [{"name": "personal", "active": False, "usage": None, "no_quota_api": True}],
        )

    def test_list_keeps_the_last_reading_when_rate_limited(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        now = int(time.time())
        good = gu.UsageSnapshot(UsageWindow(73, now + 86400, 10080), None, "SuperGrok", None, now, None)
        limited = gu.UsageSnapshot(None, None, None, None, None, "HTTP 429 from usage endpoint")
        output = io.StringIO()
        with mock.patch.object(gu, "fetch_usage", side_effect=[good, limited]):
            with redirect_stdout(io.StringIO()):
                ga.cmd_list()
            with redirect_stdout(output):
                ga.cmd_list()
        row = next(line for line in _ANSI_RE.sub("", output.getvalue()).splitlines() if "personal" in line)
        self.assertIn("73%", row)
        self.assertIn(" · ERR 429", row)

    def test_updated_shows_no_time_when_only_the_plan_lookup_worked(self) -> None:
        plan_only = gu.UsageSnapshot(None, None, "SuperGrok", None, int(time.time()), "HTTP 429 from usage endpoint")
        self.assertEqual(gu.format_refreshed_at(plan_only), "ERR 429")

    def test_usage_json_empty_array_when_no_active_profile(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "saved.json", _auth()))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.main(["usage", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), [])

    def test_list_never_prints_tokens(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(ga.cmd_list(), 0)
        listing = output.getvalue()
        self.assertIn("person@example.test", listing)
        self.assertIn("principal-1", listing)
        self.assertNotIn("secret-access-token", listing)
        self.assertNotIn("secret-refresh-token", listing)

    def test_refresh_profile_restores_original_auth_and_saves_rotation(self) -> None:
        original = _auth("active@example.test", "active")
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(ga._auth_file(), original))
        self.assertTrue(ga._write_json(profile, _auth()))

        def refresh() -> int:
            rotated = ga._read_json(ga._auth_file())
            assert rotated is not None
            rotated["https://auth.x.ai::client"]["key"] = "rotated-access-token"
            self.assertTrue(ga._write_json(ga._auth_file(), rotated))
            return 0

        with mock.patch.object(ga, "_run_grok_refresh", side_effect=refresh):
            self.assertEqual(ga._refresh_profile(profile), 0)

        self.assertEqual(
            ga._claims(ga._read_json(ga._auth_file()))["email"], "active@example.test"
        )
        rotated = ga._load_profile(profile)
        assert rotated is not None
        self.assertEqual(
            rotated["https://auth.x.ai::client"]["key"], "rotated-access-token"
        )

    def test_refresh_profile_uses_shared_success_panel(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _auth()))

        with mock.patch.object(ga, "_run_grok_refresh", return_value=0):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(ga.cmd_refresh("personal"), 0)

        text = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("✅ Refreshed Grok profile: personal", text)
        self.assertIn("Profile: personal", text)
        self.assertNotIn("secret-access-token", text)
        self.assertNotIn("secret-refresh-token", text)

    def test_refresh_all_prints_panels_table_and_summary(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "a.json", _auth(principal="a")))
        self.assertTrue(ga._write_json(self.account_dir / "b.json", _auth(principal="b")))

        with mock.patch.object(ga, "_run_grok_refresh", return_value=0):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(ga.cmd_refresh("--all"), 0)

        text = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("✅ Refreshed Grok profile: a", text)
        self.assertIn("✅ Refreshed Grok profile: b", text)
        self.assertIn("Saved Grok profiles", text)
        self.assertIn("✅ All 2 profile(s) refreshed.", text)

    def test_refresh_active_prints_current_claims_panel(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _auth()))
        ga._set_marker(profile)

        with mock.patch.object(ga, "_run_grok_refresh", return_value=0):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(ga.cmd_refresh(None), 0)

        text = _ANSI_RE.sub("", output.getvalue())
        self.assertIn("✅ Refreshed active Grok auth.", text)
        self.assertIn("(synced back to profile: personal)", text)
        self.assertIn("Current Auth Claims", text)

    def test_remove_no_args_opens_interactive_picker_and_removes(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        self.assertTrue(
            ga._write_json(
                self.account_dir / "work.json",
                _auth("work@example.test", "principal-2"),
            )
        )

        with mock.patch("builtins.input", return_value="2"):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = ga.cmd_remove_interactive()

        text = _ANSI_RE.sub("", out.getvalue())
        self.assertEqual(rc, 0)
        self.assertIn("1) personal", text)
        self.assertIn("2) work", text)
        self.assertFalse((self.account_dir / "work.json").is_file())
        self.assertTrue((self.account_dir / "personal.json").is_file())

    def test_remove_no_args_cancel_leaves_all_profiles_on_disk(self) -> None:
        self.assertTrue(ga._write_json(self.account_dir / "personal.json", _auth()))
        self.assertTrue(
            ga._write_json(
                self.account_dir / "work.json",
                _auth("work@example.test", "principal-2"),
            )
        )

        with mock.patch("builtins.input", side_effect=EOFError):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = ga.cmd_remove_interactive()

        self.assertEqual(rc, 1)
        self.assertTrue((self.account_dir / "personal.json").is_file())
        self.assertTrue((self.account_dir / "work.json").is_file())

    def test_remove_no_args_reports_when_no_saved_profiles(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = ga.cmd_remove_interactive()

        self.assertEqual(rc, 1)
        self.assertIn("No saved Grok profiles.", _ANSI_RE.sub("", err.getvalue()))

    def test_main_dispatches_remove_no_args_to_interactive_picker(self) -> None:
        with mock.patch.object(ga, "cmd_remove_interactive", return_value=0) as interactive:
            rc = ga.main(["remove"])

        self.assertEqual(rc, 0)
        interactive.assert_called_once_with()

    def test_save_no_args_derives_name_from_email(self) -> None:
        self.assertTrue(ga._write_json(ga._auth_file(), _auth()))
        with redirect_stdout(io.StringIO()):
            rc = ga.main(["save"])

        self.assertEqual(rc, 0)
        self.assertTrue((self.account_dir / "person.json").is_file())

    def test_save_no_args_fails_on_missing_email_sentinel(self) -> None:
        payload = _auth()
        del payload["https://auth.x.ai::client"]["email"]
        self.assertTrue(ga._write_json(ga._auth_file(), payload))
        self.assertEqual(ga._claims(payload)["email"], "—")

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = ga.cmd_save(None)

        self.assertEqual(rc, 1)
        self.assertIn("No valid Grok OAuth login found", _ANSI_RE.sub("", err.getvalue()))
        self.assertFalse(list(self.account_dir.glob("*.json")))
        self.assertFalse((self.account_dir / "_.json").is_file())

    def test_a_misfiled_foreign_credential_is_flagged_malformed(self) -> None:
        # Given: a genuine Grok OAuth record (auth_mode/refresh_token/email present)
        self.assertFalse(ga._claims(_auth())["malformed"])
        # Given: plan.md §2.4's failure mode mirrored the other way — an
        # Antigravity/Google credential dropped into the grok accounts dir by
        # mistake. It parses as JSON but has no key that looks like a Grok record.
        foreign = {"authenticated_user_account": {"access_token": "x", "expiry_date": 1}}
        claims = ga._claims(foreign)
        # Then: reported as malformed, not silently read as a blank/expired account
        self.assertTrue(claims["malformed"])

    def test_help_alias_prints_help(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = ga.main(["help"])

        self.assertEqual(rc, 0)
        text = _ANSI_RE.sub("", out.getvalue())
        self.assertIn("grok-accounts save [<name>]", text)
        self.assertIn("-h | --help | help", text)

    def test_unknown_command_still_rejected_after_reshape(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = ga.main(["frobnicate"])

        self.assertEqual(rc, 1)
        self.assertIn(
            "Unknown command: frobnicate", _ANSI_RE.sub("", err.getvalue())
        )


class GrokAutoswitchTests(unittest.TestCase):
    """The weekly SuperGrok window drives the shared autoswitch engine."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.account_dir = home / "accounts"
        env = mock.patch.dict(
            os.environ,
            {
                "GROK_HOME": str(home / ".grok"),
                "GROK_ACCOUNT_DIR": str(self.account_dir),
                "AI_ACCOUNTS_CONFIG_JSON": str(home / "config.json"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        aw.save_config(
            {"enabled": True, "notify": "none", "switch_when_used_pct": 90, "reset_notify": False}
        )

    def _setup(self, used_by_token: dict[str, int | None]) -> None:
        """Active `personal` (token-a) plus spare `work` (token-b), canned usage.

        The probe may only see each saved profile's OWN token — a None entry is
        a quota read that fails."""
        for name, email, principal, token in (
            ("personal", "person@example.test", "principal-1", "token-a"),
            ("work", "work@example.test", "principal-2", "token-b"),
        ):
            payload = _auth(email, principal)
            payload["https://auth.x.ai::client"]["key"] = token
            self.assertTrue(ga._write_json(self.account_dir / f"{name}.json", payload))
            if name == "personal":
                self.assertTrue(ga._write_json(ga._auth_file(), payload))
        (self.account_dir / ".current-profile").write_text("personal", encoding="utf-8")

        def fake_fetch(token: str | None, **_kw) -> gu.UsageSnapshot:
            used = used_by_token.get(token or "")
            if used is None:
                return gu.UsageSnapshot(None, None, None, None, None, "network error")
            window = UsageWindow(percentage=used, reset_time=None, window_minutes=10080)
            return gu.UsageSnapshot(window, None, "SuperGrok", "GrokPro", 1, None)

        patcher = mock.patch.object(gu, "fetch_usage", side_effect=fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = ga.main(["autoswitch"])
        return rc, _ANSI_RE.sub("", out.getvalue())

    def _live_email(self) -> str:
        return ga._claims(ga._read_json(ga._auth_file()))["email"]

    def test_autoswitch_moves_off_an_exhausted_active_profile(self) -> None:
        # Given: the active account has spent its weekly quota
        self._setup({"token-a": 95, "token-b": 10})
        # When: the unattended check runs (stdout is not a TTY)
        with mock.patch.object(ga.subprocess, "run") as spawn:
            rc, out = self._run()
        # Then: the spare is now live, and nothing was spawned unattended
        self.assertEqual(rc, 0)
        self.assertEqual(self._live_email(), "work@example.test")
        self.assertIn("personal → work", out)
        spawn.assert_not_called()

    def test_autoswitch_stays_put_while_the_active_profile_has_quota(self) -> None:
        self._setup({"token-a": 10, "token-b": 0})
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(self._live_email(), "person@example.test")
        self.assertIn("below the switch threshold", out)

    def test_autoswitch_uses_the_live_token_after_grok_rotates_it(self) -> None:
        self._setup({"token-live": 100, "token-b": 0})
        live = ga._read_json(ga._auth_file())
        live["https://auth.x.ai::client"]["key"] = "token-live"
        self.assertTrue(ga._write_json(ga._auth_file(), live))

        self.assertEqual(self._run()[0], 0)

        self.assertEqual(self._live_email(), "work@example.test")

    def test_autoswitch_skips_a_spare_whose_quota_cannot_be_read(self) -> None:
        self._setup({"token-a": 100, "token-b": None})
        rc, out = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(self._live_email(), "person@example.test")
        self.assertIn("no other", out)

    def test_interactive_autoswitch_resumes_with_grok_continue(self) -> None:
        # Given: an exhausted account, run from a real terminal with grok installed
        self._setup({"token-a": 95, "token-b": 10})
        done = mock.Mock(returncode=0)
        with (
            mock.patch.object(ga.sys.stdout, "isatty", return_value=True, create=True),
            mock.patch.object(ga.shutil, "which", return_value="/usr/bin/grok"),
            mock.patch.object(ga.subprocess, "run", return_value=done) as spawn,
            redirect_stderr(io.StringIO()),
        ):
            rc = ga.main(["autoswitch"])
        # Then: a NEW grok session continues the last conversation
        self.assertEqual(rc, 0)
        spawn.assert_called_once_with(["/usr/bin/grok", "--continue"])


def _oidc_auth(expires_at: str = "2030-01-02T03:04:05Z") -> ga.JsonDict:
    """A credential that carries its own issuer/client id, so the direct OIDC
    refresh path can run (the plain `_auth()` fixture deliberately does not)."""
    payload = _auth()
    record = payload["https://auth.x.ai::client"]
    record["oidc_issuer"] = "https://auth.example.test"
    record["oidc_client_id"] = "client-id-placeholder"
    record["expires_at"] = expires_at
    return payload


class GrokDirectRefreshTests(unittest.TestCase):
    """The direct OIDC refresh grant: discovery, secretless probe, and the
    revoked / client-auth / transient split that decides the fallback."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        self.account_dir = home / ".ai-accounts" / "grok" / "accounts"
        environment = mock.patch.dict(
            os.environ,
            {
                "GROK_HOME": str(home / ".grok"),
                "GROK_ACCOUNT_DIR": str(self.account_dir),
            },
            clear=False,
        )
        environment.start()
        self.addCleanup(environment.stop)
        ga._TOKEN_ENDPOINTS.clear()
        self.addCleanup(ga._TOKEN_ENDPOINTS.clear)
        usage = mock.patch.object(gu, "fetch_usage", return_value=gu.empty_usage())
        usage.start()
        self.addCleanup(usage.stop)

    # ── discovery ────────────────────────────────────────────────────────

    def test_token_endpoint_read_from_well_known_and_cached(self) -> None:
        document = mock.MagicMock()
        document.__enter__.return_value.read.return_value = (
            b'{"token_endpoint": "https://auth.example.test/oauth2/token"}'
        )

        with mock.patch("urllib.request.urlopen", return_value=document) as opened:
            first = ga._token_endpoint("https://auth.example.test/")
            second = ga._token_endpoint("https://auth.example.test/")

        self.assertEqual(first, "https://auth.example.test/oauth2/token")
        self.assertEqual(second, first)
        opened.assert_called_once()
        self.assertEqual(
            opened.call_args.args[0],
            "https://auth.example.test/.well-known/openid-configuration",
        )

    def test_token_endpoint_returns_none_when_discovery_fails(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            self.assertIsNone(ga._token_endpoint("https://auth.example.test"))

    def test_token_endpoint_rejects_http_issuer(self) -> None:
        # Issuer must be HTTPS to protect against downgrade attacks
        self.assertIsNone(ga._token_endpoint("http://auth.example.test"))

    def test_token_endpoint_rejects_mismatched_netloc(self) -> None:
        # Token endpoint must belong to same host as issuer
        document = mock.MagicMock()
        document.__enter__.return_value.read.return_value = (
            b'{"token_endpoint": "https://evil.example.test/oauth2/token"}'
        )
        with mock.patch("urllib.request.urlopen", return_value=document):
            self.assertIsNone(ga._token_endpoint("https://auth.example.test/"))

    # ── classification ───────────────────────────────────────────────────

    def test_error_classification_splits_revoked_client_auth_and_transient(self) -> None:
        revoked = ga._http_error_message(400, '{"error": "invalid_grant"}')
        secret = ga._http_error_message(401, '{"error": "invalid_client"}')
        bare401 = ga._http_error_message(401, "")
        transient = ga._http_error_message(503, "upstream unavailable")

        self.assertTrue(ga._is_revoked_error(revoked))
        self.assertFalse(ga._needs_client_secret(revoked))
        self.assertTrue(ga._needs_client_secret(secret))
        self.assertTrue(ga._needs_client_secret(bare401))
        self.assertFalse(ga._is_revoked_error(secret))
        self.assertFalse(ga._is_revoked_error(transient))
        self.assertFalse(ga._needs_client_secret(transient))
        self.assertIn("503", transient)

    # ── the grant itself ─────────────────────────────────────────────────

    def test_refresh_grant_is_attempted_without_a_client_secret(self) -> None:
        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga, "oauth_token_refresh", return_value=({"access_token": "new"}, None)
            ) as posted,
        ):
            ga._oidc_refresh(ga._record(_oidc_auth()))

        url, body = posted.call_args.args
        self.assertEqual(url, "https://auth.example.test/t")
        self.assertEqual(body["grant_type"], "refresh_token")
        self.assertEqual(body["client_id"], "client-id-placeholder")
        self.assertNotIn("client_secret", body)
        self.assertTrue(posted.call_args.kwargs["form_encoded"])

    def test_credential_without_issuer_never_touches_the_network(self) -> None:
        with mock.patch.object(ga, "_token_endpoint") as discovery:
            _, error = ga._direct_refresh(_auth())

        discovery.assert_not_called()
        self.assertTrue(error.startswith("unsupported"))

    def test_response_rotates_refresh_token_and_recomputes_iso_expiry(self) -> None:
        response = {
            "access_token": "fresh-access-token",
            "refresh_token": "fresh-refresh-token",
            "expires_in": 3600,
        }
        updated = ga._apply_refreshed(_oidc_auth(), response)

        record = ga._record(updated)
        self.assertEqual(record["key"], "fresh-access-token")
        self.assertEqual(record["refresh_token"], "fresh-refresh-token")
        expires = ga._claims(updated)["expires_at"]
        self.assertTrue(expires.endswith("Z"), expires)
        seconds = (
            ga.datetime.fromisoformat(expires.replace("Z", "+00:00"))
            - ga.datetime.now(ga.timezone.utc)
        ).total_seconds()
        self.assertTrue(3400 < seconds <= 3600, seconds)

    def test_absent_refresh_token_in_response_keeps_the_stored_one(self) -> None:
        updated = ga._apply_refreshed(
            _oidc_auth(), {"access_token": "fresh-access-token", "expires_in": 60}
        )
        self.assertEqual(ga._record(updated)["refresh_token"], "secret-refresh-token")

    def test_unknown_credential_shape_is_not_given_an_invented_field(self) -> None:
        payload = _oidc_auth()
        del payload["https://auth.x.ai::client"]["key"]
        self.assertIsNone(ga._apply_refreshed(payload, {"access_token": "fresh"}))

    # ── wiring: refresh ──────────────────────────────────────────────────

    def test_profile_refresh_uses_the_direct_grant_and_skips_the_cli(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga,
                "oauth_token_refresh",
                return_value=({"access_token": "fresh-access-token", "expires_in": 3600}, None),
            ),
            mock.patch.object(ga, "_run_grok_refresh") as cli,
        ):
            self.assertEqual(ga._refresh_profile(profile), 0)

        cli.assert_not_called()
        self.assertEqual(ga._record(ga._load_profile(profile))["key"], "fresh-access-token")

    def test_active_profile_refreshes_from_the_live_auth_file(self) -> None:
        """x.ai rotates the refresh token on use and kills the old one, so a
        Grok CLI refresh leaves the saved copy holding a spent token. The
        active profile must present the live file's token, not the stale copy,
        or the account reports itself permanently revoked while still valid."""
        profile = self.account_dir / "personal.json"
        stale = _oidc_auth()
        stale["https://auth.x.ai::client"]["refresh_token"] = "spent-refresh-token"
        self.assertTrue(ga._write_json(profile, stale))
        live = _oidc_auth()
        live["https://auth.x.ai::client"]["refresh_token"] = "rotated-refresh-token"
        self.assertTrue(ga._write_json(ga._auth_file(), live))
        ga._marker_file().write_text("personal", encoding="utf-8")

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga,
                "oauth_token_refresh",
                return_value=({"access_token": "fresh-access-token"}, None),
            ) as posted,
        ):
            self.assertEqual(ga._refresh_profile(profile), 0)

        self.assertEqual(posted.call_args.args[1]["refresh_token"], "rotated-refresh-token")
        self.assertEqual(ga._record(ga._load_profile(profile))["key"], "fresh-access-token")

    def test_client_secret_requirement_falls_back_to_the_grok_cli(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))
        rejection = (None, "client-auth: token endpoint requires client authentication")

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(ga, "oauth_token_refresh", return_value=rejection),
            mock.patch.object(ga, "_run_grok_refresh", return_value=0) as cli,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(ga._refresh_profile(profile), 0)

        cli.assert_called_once()

    def test_transient_failure_falls_back_to_the_grok_cli(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga, "oauth_token_refresh", return_value=(None, "network error: timed out")
            ),
            mock.patch.object(ga, "_run_grok_refresh", return_value=0) as cli,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(ga._refresh_profile(profile), 0)

        cli.assert_called_once()

    def test_active_profile_cli_refresh_keeps_the_rotated_live_auth(self) -> None:
        # x.ai kills the refresh token it replaces, so restoring the pre-refresh
        # auth file after the CLI rotated it would leave Grok logged out.
        live = _oidc_auth()
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, live))
        self.assertTrue(ga._write_json(ga._auth_file(), live))
        ga._marker_file().write_text("personal", encoding="utf-8")

        def refresh() -> int:
            rotated = ga._read_json(ga._auth_file())
            assert rotated is not None
            rotated["https://auth.x.ai::client"]["refresh_token"] = "rotated-refresh-token"
            self.assertTrue(ga._write_json(ga._auth_file(), rotated))
            return 0

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga, "oauth_token_refresh", return_value=(None, "network error: timed out")
            ),
            mock.patch.object(ga, "_run_grok_refresh", side_effect=refresh),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(ga._refresh_profile(profile), 0)

        auth = ga._read_json(ga._auth_file())
        assert auth is not None
        self.assertEqual(auth["https://auth.x.ai::client"]["refresh_token"], "rotated-refresh-token")

    def test_revoked_refresh_token_fails_without_spawning_the_cli(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))
        rejection = (None, "revoked: refresh token rejected (invalid_grant)")

        err = io.StringIO()
        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(ga, "oauth_token_refresh", return_value=rejection),
            mock.patch.object(ga, "_run_grok_refresh") as cli,
            redirect_stderr(err),
        ):
            self.assertEqual(ga._refresh_profile(profile), 1)

        cli.assert_not_called()
        self.assertIn("login-switch personal", _ANSI_RE.sub("", err.getvalue()))

    def test_refresh_output_never_leaks_a_token(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga,
                "oauth_token_refresh",
                return_value=(
                    {
                        "access_token": "fresh-access-token",
                        "refresh_token": "fresh-refresh-token",
                        "expires_in": 3600,
                    },
                    None,
                ),
            ),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(ga.cmd_refresh("personal"), 0)

        text = out.getvalue() + err.getvalue()
        for secret in (
            "fresh-access-token",
            "fresh-refresh-token",
            "secret-refresh-token",
            "secret-access-token",
        ):
            self.assertNotIn(secret, text)

    # ── wiring: switch ───────────────────────────────────────────────────

    def test_expired_token_is_refreshed_on_switch(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth("2020-01-01T00:00:00Z")))

        with (
            mock.patch.object(ga, "_token_endpoint", return_value="https://auth.example.test/t"),
            mock.patch.object(
                ga,
                "oauth_token_refresh",
                return_value=({"access_token": "fresh-access-token", "expires_in": 3600}, None),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(ga.cmd_switch("personal"), 0)

        self.assertEqual(ga._record(ga._read_json(ga._auth_file()))["key"], "fresh-access-token")
        self.assertEqual(ga._record(ga._load_profile(profile))["key"], "fresh-access-token")

    def test_switch_folds_the_live_rotated_token_into_the_outgoing_profile(self) -> None:
        # x.ai kills the refresh token it just replaced. The CLI writes the
        # new one only to the live auth file, so leaving that account must
        # copy it back or the next switch to it cannot renew.
        personal = self.account_dir / "personal.json"
        stale = _auth()
        stale["https://auth.x.ai::client"]["refresh_token"] = "spent-refresh-token"
        stale["https://auth.x.ai::client"]["key"] = "spent-access-token"
        live = _auth()
        live["https://auth.x.ai::client"]["refresh_token"] = "rotated-refresh-token"
        live["https://auth.x.ai::client"]["key"] = "rotated-access-token"
        self.assertTrue(ga._write_json(personal, stale))
        self.assertTrue(
            ga._write_json(
                self.account_dir / "work.json",
                _auth("work@example.test", "principal-2"),
            )
        )
        self.assertTrue(ga._write_json(ga._auth_file(), live))
        ga._set_marker(personal)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(ga.cmd_switch("work"), 0)

        saved = ga._record(ga._load_profile(personal))
        assert saved is not None
        self.assertEqual(saved["refresh_token"], "rotated-refresh-token")
        self.assertEqual(saved["key"], "rotated-access-token")
        self.assertEqual(
            ga._claims(ga._read_json(ga._auth_file()))["email"], "work@example.test"
        )

    def test_switch_leaves_a_fresh_token_alone(self) -> None:
        profile = self.account_dir / "personal.json"
        self.assertTrue(ga._write_json(profile, _oidc_auth()))

        with (
            mock.patch.object(ga, "oauth_token_refresh") as posted,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(ga.cmd_switch("personal"), 0)

        posted.assert_not_called()

    def test_skew_window_is_five_minutes(self) -> None:
        self.assertEqual(ga._REFRESH_SKEW_SECONDS, 300)
        now = ga.datetime.now(ga.timezone.utc)

        def at(seconds: int) -> ga.JsonDict:
            when = now + ga.timedelta(seconds=seconds)
            return {"expires_at": when.isoformat().replace("+00:00", "Z")}

        self.assertTrue(ga._token_expired_or_soon(at(-1)))
        self.assertTrue(ga._token_expired_or_soon(at(120)))
        self.assertFalse(ga._token_expired_or_soon(at(1800)))
        self.assertFalse(ga._token_expired_or_soon({}))
        self.assertFalse(ga._token_expired_or_soon({"expires_at": "not-a-date"}))


# ── profile_secrets adoption: migration, store-unavailable fallback, remove,
# ── backup (fixture-driven, see tests/conftest.py's `profile_store`) ─────────

def _grok_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GROK_HOME", str(tmp_path / ".grok"))
    monkeypatch.setenv("GROK_ACCOUNT_DIR", str(tmp_path / "accounts"))
    return tmp_path / "accounts"


def test_grok_legacy_nested_profile_migrates_on_first_load(tmp_path, monkeypatch, profile_store, capsys):
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_auth()), encoding="utf-8")

    assert ga._load_profile(path) == _auth()
    on_disk = json.loads(path.read_text())
    assert "https://auth.x.ai::client" not in on_disk
    assert on_disk["email"] == "person@example.test"
    assert on_disk[ps.SECRETS_KEY]["has_refresh_token"] is True
    assert "secret-refresh-token" not in path.read_text()
    assert "secret-access-token" not in path.read_text()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert profile_store.slots  # tokens now live in the fake store
    assert capsys.readouterr().err.count("Moved secrets") == 1


def test_grok_legacy_profile_migration_is_idempotent(tmp_path, monkeypatch, profile_store, capsys):
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_auth()), encoding="utf-8")

    assert ga._load_profile(path) == _auth()
    migrated = path.read_bytes()
    assert ga._load_profile(path) == _auth()
    assert path.read_bytes() == migrated
    assert capsys.readouterr().err.count("Moved secrets") == 1


def test_grok_unavailable_store_keeps_profile_byte_identical(tmp_path, monkeypatch, profile_store, capsys):
    profile_store.unavailable = True
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    # Already in the flattened on-disk shape (as if saved by an earlier run
    # with a store available) — the nested vendor shape always gets reshaped
    # once regardless of store availability (its record key can itself
    # contain literal dots), so this is the shape that actually exercises
    # profile_secrets' own "no write on failed store" contract.
    path.write_text(json.dumps(ga._flatten(_auth())), encoding="utf-8")
    before = path.read_bytes()

    assert ga._load_profile(path) == _auth()
    assert path.read_bytes() == before
    assert capsys.readouterr().err.count("No OS credential store") == 1


def test_grok_legacy_nested_profile_reshapes_even_without_a_store(tmp_path, monkeypatch, profile_store, capsys):
    """The nested vendor shape's record key (e.g. "https://auth.x.ai::client")
    contains literal dots and can't be a profile_secrets dotted-field path, so
    it is always reshaped flat on first read — even with no credential store
    to migrate the secret into. Distinct from the byte-identical case above
    (which seeds an already-flat file): this starts from the raw nested shape
    and only asserts the *second* read is then stable."""
    profile_store.unavailable = True
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_auth()), encoding="utf-8")

    assert ga._load_profile(path) == _auth()
    reshaped = path.read_bytes()
    on_disk = json.loads(path.read_text())
    assert "https://auth.x.ai::client" not in on_disk
    assert on_disk["email"] == "person@example.test"
    # store unavailable: the secret stays inline (fallback, never lost)
    assert on_disk["refresh_token"] == "secret-refresh-token"
    assert capsys.readouterr().err.count("No OS credential store") == 1

    assert ga._load_profile(path) == _auth()
    assert path.read_bytes() == reshaped
    assert "No OS credential store" not in capsys.readouterr().err


def test_grok_metadata_only_listing_still_reports_refreshable_after_migration(
    tmp_path, monkeypatch, profile_store
) -> None:
    """cmd_list's fetch_usage=False path reads via `_load_profile_metadata`
    (never touches the store), which strips `refresh_token` for a migrated
    profile — the "refreshable" claim must fall back to the `_secrets`
    marker's `has_refresh_token` flag instead of reading as a browser login."""
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_auth()), encoding="utf-8")
    ga._load_profile(path)  # migrate: refresh_token now lives in the store

    meta = ga._load_profile_metadata(path)
    assert "refresh_token" not in ga._record(meta)
    claims = ga._claims(meta)
    assert claims["refreshable"] is True


def test_grok_remove_deletes_the_store_entry(tmp_path, monkeypatch, profile_store):
    account_dir = _grok_env(monkeypatch, tmp_path)
    path = account_dir / "personal.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_auth()), encoding="utf-8")
    ga._load_profile(path)  # migrate so the store actually holds the secret
    assert profile_store.slots

    assert ga.cmd_remove("personal") == 0
    assert not path.exists()
    assert not profile_store.slots


def test_grok_backup_keeps_one_latest_and_prunes_old_plaintext(tmp_path, monkeypatch, profile_store):
    account_dir = _grok_env(monkeypatch, tmp_path)
    assert ga._write_json(ga._auth_file(), _auth("first@example.test", "first"))
    assert ga._backup_active()
    assert ga._write_json(ga._auth_file(), _auth("second@example.test", "second"))
    assert ga._backup_active()

    backed_up = ps.read_backup("grok")
    assert backed_up is not None
    assert json.loads(backed_up)["https://auth.x.ai::client"]["email"] == "second@example.test"

    # a stray legacy-style plaintext backup file gets pruned by the same call
    backups_dir = account_dir.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    (backups_dir / "auth.backup-20200101-000000.json").write_text("{}", encoding="utf-8")
    assert ga._backup_active()
    assert not list(backups_dir.glob("auth.backup-*.json"))


def test_grok_switch_still_works_when_store_is_unavailable(tmp_path, monkeypatch, profile_store, capsys):
    account_dir = _grok_env(monkeypatch, tmp_path)
    monkeypatch.setattr(ga.grok_usage, "fetch_usage", lambda *a, **k: ga.grok_usage.empty_usage())
    ga._write_json(ga._auth_file(), _auth("old@example.test", "old"))
    profile = account_dir / "personal.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(json.dumps(_auth()), encoding="utf-8")
    profile_store.unavailable = True

    assert ga.cmd_switch("personal") == 0
    assert ga._read_json(ga._auth_file())["https://auth.x.ai::client"]["email"] == "person@example.test"
    capsys.readouterr()


if __name__ == "__main__":
    unittest.main()
