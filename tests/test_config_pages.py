"""Settings pages: rows that live one level down, behind the row that opens them.

The page mechanism is schema-driven, so most of this runs on a small made-up
schema; the last section checks the one real page (AI CLI updates).
"""

from __future__ import annotations

import io
from dataclasses import replace

import pytest

from ai_accounts import _utils as u
from ai_accounts import autoswitch as aw
from ai_accounts import autoswitch_timer as at
from ai_accounts import config_menu as cm
from ai_accounts import config_schema as cs
from ai_accounts._keyreader import Key, KeyEvent
from ai_accounts._present import _ANSI_RE, visible_len
from ai_accounts.providers import PROVIDERS


def flag(key, default=True, **kwargs):
    return cs.Field(key=key, type=bool, default=default, label=key.title(), help=f"About {key}.", **kwargs)


FIELDS = (
    flag("first", group="General"),
    flag("parent", group="General"),
    flag("child_a", group="Kids", page="parent"),
    flag("child_b", group="Kids", page="parent", note=lambda lang: "not here"),
    flag("last", group="General"),
)
ENTER, ESC = KeyEvent(Key.ENTER), KeyEvent(Key.ESCAPE)
UP, DOWN, RIGHT = KeyEvent(Key.UP), KeyEvent(Key.DOWN), KeyEvent(Key.RIGHT)


def char(c):
    return KeyEvent(Key.CHAR, c)


def start(**kwargs):
    return cm.MenuState(values={f.key: f.default for f in FIELDS}, **kwargs)


def press(state, *events, fields=FIELDS):
    for event in events:
        state = cm.step(state, event, fields)
    return state


def frame(state, fields=FIELDS, **kwargs):
    kwargs.setdefault("mode", "wide")
    lines = cm.render(
        "Settings", fields, {"language": "en", **state.values}, state.cursor,
        page=state.page, confirm_reset=state.confirm_reset, confirm_schedule=state.confirm_schedule, **kwargs,
    )
    return "\n".join(_ANSI_RE.sub("", line) for line in lines)


# ── what is on which page ────────────────────────────────────────────────────


def test_a_page_holds_its_own_switch_first_and_the_main_list_hides_the_rest():
    assert [f.key for f in cm.page_rows(FIELDS)] == ["first", "parent", "last"]
    assert [f.key for f in cm.page_rows(FIELDS, "parent")] == ["parent", "child_a", "child_b"]


def test_the_main_row_says_it_opens_and_how_many_are_on():
    state = start()
    assert "On · 2/2 ›" in frame(state)
    state = replace(state, values={**state.values, "child_a": False})
    assert "On · 1/2 ›" in frame(state)
    state = replace(state, values={**state.values, "parent": False})
    row = next(line for line in frame(state).splitlines() if "Parent" in line)
    assert "Off ›" in row and "/2" not in row


def test_a_page_shows_its_rows_their_notes_and_where_it_is():
    text = frame(press(start(cursor=1), ENTER))
    assert "Settings › Parent" in text
    assert "Child_A" in text and "Kids" in text
    assert "First" not in text and "Last" not in text and "General" not in text
    assert "On   not here" in next(line for line in text.splitlines() if "Child_B" in line)  # as wide as "Off"
    assert "›" not in next(line for line in text.splitlines()[1:] if "Parent" in line)


def test_a_narrow_page_keeps_its_name_and_its_borders():
    lines = frame(press(start(cursor=1), ENTER), mode="narrow", width=30).splitlines()
    assert "‹ Parent" in lines[0]
    assert {visible_len(line) for line in lines} == {30}
    assert any("not here" in line for line in lines)


def test_the_page_box_keeps_one_width_while_the_cursor_moves():
    page = press(start(cursor=1), ENTER)
    assert len({len(frame(replace(page, cursor=c)).splitlines()[0]) for c in range(3)}) == 1


def test_switches_under_a_page_that_is_off_are_not_painted_as_active():
    page = press(start(cursor=1), ENTER)

    def child_row(state):
        lines = cm.render("S", FIELDS, {"language": "en", **state.values}, 0, page="parent", mode="wide")
        return next(line for line in lines if "Child_A" in line)

    assert f"{cm.GREEN}On" in child_row(page)
    assert f"{cm.DIM}On" in child_row(press(page, RIGHT))


# ── keys ─────────────────────────────────────────────────────────────────────


def test_enter_opens_the_page_and_changes_nothing():
    opened = press(start(cursor=1), ENTER)
    assert (opened.page, opened.cursor) == ("parent", 0)
    assert opened.touched == frozenset() and not opened.pending_save


@pytest.mark.parametrize("key", [RIGHT, char(" ")])
def test_the_main_row_can_be_switched_without_opening_it(key):
    after = press(start(cursor=1), key)
    assert after.page is None
    assert after.values["parent"] is False and after.touched == {"parent"}


@pytest.mark.parametrize("back", [ESC, char("q")])
def test_leaving_a_page_returns_to_the_row_that_opened_it(back):
    after = press(start(cursor=1), ENTER, DOWN, DOWN, back)
    assert (after.page, after.cursor, after.quitting) == (None, 1, False)


def test_ctrl_c_quits_from_a_page():
    assert press(start(cursor=1), ENTER, KeyEvent(Key.CTRL_C)).quitting


@pytest.mark.parametrize("key", [ENTER, RIGHT, char(" ")])
def test_a_row_on_a_page_is_switched_on_its_own(key):
    after = press(start(cursor=1), ENTER, DOWN, key)
    assert after.values["child_a"] is False
    assert after.values["child_b"] is True and after.touched == {"child_a"}


def test_the_cursor_wraps_inside_the_page():
    page = press(start(cursor=1), ENTER)
    assert press(page, UP).cursor == 2
    assert press(page, UP, DOWN).cursor == 0


def test_space_types_a_space_while_editing():
    text = cs.Field(key="name", type=str, default="", label="Name", help="A name.", group="General")
    state = press(cm.MenuState(values={"name": ""}), ENTER, char("a"), char(" "), fields=(text,))
    assert state.edit_buffer == "a "


def test_resetting_a_page_leaves_the_other_settings_alone():
    off = {f.key: False for f in FIELDS}
    page = press(cm.MenuState(values=off, cursor=1), ENTER, char("D"))
    assert "this page" in frame(page)
    after = press(page, char("y"))
    assert after.values == {**off, "parent": True, "child_a": True, "child_b": True}
    assert after.touched == {"parent", "child_a", "child_b"}


def test_resetting_from_the_main_list_includes_the_pages():
    after = press(cm.MenuState(values={f.key: False for f in FIELDS}), char("D"), char("y"))
    assert all(after.values.values())


# ── a page whose job is not scheduled ────────────────────────────────────────


def run(monkeypatch, *events, scheduled=False, fields=None):
    """Drive the real menu loop on the real schema; returns (screen text, saved batches)."""
    saved: list[dict] = []
    monkeypatch.setattr(at, "status", lambda job=at.AUTOSWITCH: "installed" if scheduled else "not installed")
    keys = iter(events)
    out = io.StringIO()
    cm.run_menu(
        "Settings", cs.FIELDS if fields is None else fields, {**cs.defaults(), "language": "en"},
        read=lambda: next(keys, KeyEvent(Key.CTRL_C)), out=out, saver=cm._Saver(save=saved.append),
    )
    return _ANSI_RE.sub("", out.getvalue()), saved


def to_cli_page():
    main = [f.key for f in cm.page_rows(cs.FIELDS)]
    return [DOWN] * main.index("cli_update") + [ENTER]


def test_opening_a_page_whose_job_is_missing_offers_to_schedule_it(monkeypatch):
    text, saved = run(monkeypatch, *to_cli_page(), char("y"))
    assert "not scheduled" in text
    assert saved == [{"cli_update": True}]


def test_declining_to_schedule_saves_nothing_and_stays_on_the_page(monkeypatch):
    text, saved = run(monkeypatch, *to_cli_page(), char("n"), DOWN, RIGHT)
    assert saved == [{"cli_update_codex": False}]


def test_a_scheduled_or_switched_off_page_asks_nothing(monkeypatch):
    assert "not scheduled" not in run(monkeypatch, *to_cli_page(), scheduled=True)[0]
    switched_off = [*to_cli_page()[:-1], RIGHT, ENTER]
    assert "not scheduled" not in run(monkeypatch, *switched_off)[0]


# ── a save that has something to say ─────────────────────────────────────────


WARNING = "⚠️  ai-accounts is installed from ~/Documents,\nso the timer will fail"


def run_saying(capsys, *events):
    """The menu with a save that warns, each keypress waiting for the last save to end."""
    saver = cm._Saver(save=lambda updates: u.log_yellow(WARNING))
    keys = iter(events)
    on_stderr: list[str] = []

    def read():
        if (worker := saver._worker) is not None:
            worker.join()
        on_stderr.append(capsys.readouterr().err)
        return next(keys, KeyEvent(Key.CTRL_C))

    out = io.StringIO()
    cm.run_menu("t", FIELDS, {f.key: True for f in FIELDS}, read=read, out=out, saver=saver)
    return _ANSI_RE.sub("", out.getvalue()), "".join(on_stderr), capsys.readouterr().err


def test_a_warning_from_a_save_is_drawn_in_the_frame_never_over_it(capsys):
    # Printed over the frame it moved the cursor, and each repaint left the top
    # of the previous frame behind: a new box border per keypress.
    drawn, during, after = run_saying(capsys, RIGHT, DOWN, UP)
    assert during == ""
    assert "⚠ ai-accounts is installed from ~/Documents, so the timer will fail" in drawn
    assert after == ""  # already shown


def test_a_warning_with_no_frame_left_to_show_it_is_printed_on_exit(capsys):
    drawn, during, after = run_saying(capsys, RIGHT, char("q"))
    assert during == ""
    said = "so the timer will fail"  # in the frame if the worker was that quick
    assert (said in drawn) != (said in after)


# ── the numbered list for pipes ──────────────────────────────────────────────


def test_the_numbered_list_shows_page_rows_under_their_parent(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert cm.fallback_menu("t") == 0
    lines = [_ANSI_RE.sub("", line) for line in capsys.readouterr().out.splitlines()]
    parent = next(i for i, line in enumerate(lines) if "Update AI CLIs automatically" in line)
    assert "↳ " in lines[parent + 1]
    assert any(") ↳ claude: On" in line for line in lines[parent + 1:])


# ── the AI CLI page ──────────────────────────────────────────────────────────


def test_every_ai_cli_has_a_switch_and_all_are_on_by_default():
    page = cm.page_rows(cs.FIELDS, "cli_update")
    assert [f.key for f in page] == [
        "cli_update", *(f"cli_update_{p.key}" for p in PROVIDERS)
    ]
    assert aw.DEFAULTS["cli_update"] is True
    assert all(aw.DEFAULTS[f"cli_update_{p.key}"] is True for p in PROVIDERS)


def test_both_update_intervals_sit_under_their_switch_and_offer_the_same_values():
    main = [f.key for f in cm.page_rows(cs.FIELDS)]
    start = main.index("auto_update")
    assert main[start:start + 4] == ["auto_update", "auto_update_interval", "cli_update", "cli_update_interval"]
    own, clis = cs.field("auto_update_interval"), cs.field("cli_update_interval")
    assert clis.choices == own.choices == tuple(cs.UPDATE_INTERVALS)
    assert clis.default == own.default == "1h"
    assert clis.display_value("5m", "zh-TW") == own.display_value("5m", "zh-TW") == "5 分鐘"
    assert clis.display_label("zh-TW") == "↳ CLI 更新間隔"
    assert clis.display_label("en") == "↳ CLI update interval"


def test_the_page_is_named_after_what_it_updates_and_reads_in_chinese():
    parent = cs.field("cli_update")
    assert parent.display_label("en") == "Update AI CLIs automatically"
    assert parent.display_label("zh-TW") == "AI CLI 自動更新"
    claude = cs.field("cli_update_claude")
    assert claude.display_label("zh-TW") == "claude"
    assert "claude" in claude.display_help("zh-TW") and "更新" in claude.display_help("zh-TW")
    state = cm.MenuState(values={**cs.defaults(), "language": "zh-TW"}, page="cli_update")
    text = frame(state, fields=cs.FIELDS)
    assert "返回" in text and "AI CLI 自動更新" in text


def test_no_other_setting_is_hidden_on_a_page():
    assert {f.page for f in cs.FIELDS} == {None, "cli_update"}
