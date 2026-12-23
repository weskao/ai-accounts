"""A `list` row whose live query failed shows that account's last good reading."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from ai_accounts import autoswitch, usage_cache
from ai_accounts.claude_usage import ExtraUsage, UsageSnapshot
from ai_accounts.usage_format import ResetVouchers, UsageWindow

_LIMITED = "HTTP 429 from usage endpoint"


def _reading(*, five_hour_reset: int | None, weekly_reset: int, read_at: int) -> UsageSnapshot:
    return UsageSnapshot(
        UsageWindow(45, five_hour_reset, 300),
        UsageWindow(12, weekly_reset, 10080),
        "Max",
        read_at,
        None,
        ResetVouchers(1, (weekly_reset,)),
        ExtraUsage(6626, 10000, 2, "USD", 66),
    )


def _failed(error: str = _LIMITED) -> UsageSnapshot:
    return UsageSnapshot(None, None, "Max", None, error)


@pytest.fixture
def profile(tmp_path: Path) -> Path:
    path = tmp_path / "accounts" / "work.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    return path


def _list(profile: Path, usage: UsageSnapshot, identity: object = "user@example.com") -> UsageSnapshot:
    return usage_cache.with_last_readings("claude", [(profile, identity, usage)])[0]


def _good(now: int) -> UsageSnapshot:
    return _reading(five_hour_reset=now + 3600, weekly_reset=now + 86400, read_at=now)


@pytest.mark.parametrize("error", [_LIMITED, "HTTP 503 from usage endpoint", "network error"])
def test_transient_failure_restores_the_whole_reading_and_keeps_the_error(profile, error) -> None:
    good = _good(int(time.time()))
    assert _list(profile, good) == good
    shown = _list(profile, _failed(error))
    assert shown.error == error
    assert (shown.five_hour, shown.seven_day, shown.refreshed_at) == (
        good.five_hour, good.seven_day, good.refreshed_at)
    assert (shown.reset_vouchers, shown.credits) == (good.reset_vouchers, good.credits)


@pytest.mark.parametrize("error", ["HTTP 401 from usage endpoint", "missing access token"])
def test_login_problem_is_not_papered_over(profile, error) -> None:
    _list(profile, _good(int(time.time())))
    assert _list(profile, _failed(error)) == _failed(error)


def test_newer_reading_the_tool_already_carries_is_not_replaced(profile) -> None:
    now = int(time.time())
    _list(profile, _good(now - 600))
    own = UsageSnapshot(None, UsageWindow(80, now + 86400, 10080), "Max", now, _LIMITED)
    assert _list(profile, own) == own


def test_reading_of_another_account_is_never_shown(profile) -> None:
    _list(profile, _good(int(time.time())))
    assert _list(profile, _failed(), "other@example.com") == _failed()


def test_unknown_account_is_neither_stored_nor_restored(profile) -> None:
    _list(profile, _good(int(time.time())), None)
    assert _list(profile, _failed(), None) == _failed()


def test_window_that_ended_since_the_reading_is_dropped(profile) -> None:
    now = int(time.time())
    _list(profile, _reading(five_hour_reset=now - 60, weekly_reset=now + 86400, read_at=now - 7200))
    shown = _list(profile, _failed())
    assert shown.five_hour is None
    assert shown.seven_day.percentage == 12


def test_window_without_a_reset_time_lasts_its_own_length(profile) -> None:
    now = int(time.time())
    _list(profile, _reading(five_hour_reset=None, weekly_reset=now + 86400, read_at=now - 6 * 3600))
    assert _list(profile, _failed()).five_hour is None


def test_nothing_is_shown_once_every_window_ended(profile) -> None:
    now = int(time.time())
    _list(profile, _reading(five_hour_reset=now - 60, weekly_reset=now - 60, read_at=now - 7200))
    assert _list(profile, _failed()) == _failed()


def test_removed_profile_leaves_the_cache_and_unlisted_ones_stay(profile) -> None:
    now = int(time.time())
    gone, other = profile.with_name("gone.json"), profile.with_name("other.json")
    for path in (gone, other):
        path.write_text("{}", encoding="utf-8")
        _list(path, _good(now))
    gone.unlink()
    _list(profile, _good(now))
    cache = json.loads((autoswitch.config_path().parent / "claude" / "last-readings.json").read_text(encoding="utf-8"))
    assert sorted(cache) == ["other", "work"]


@pytest.mark.parametrize("content", ["", "[]", '{"work": 1}', '{"work": {"identity": "user@example.com", "snapshot": {}}}'])
def test_unusable_cache_file_reads_as_no_reading(profile, content) -> None:
    path = autoswitch.config_path().parent / "claude" / "last-readings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    assert _list(profile, _failed()) == _failed()
