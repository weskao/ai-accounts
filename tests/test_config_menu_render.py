"""Tests for the pure state-to-lines config-menu renderer (``config_menu.py``).

Only the render layer is exercised here — no keypress loop, no TTY, no I/O.
Every test calls ``config_menu.render(...)`` directly with plain data and
asserts on the returned ``list[str]``. Two concerns:

  1. **Schema-driven.** The renderer must iterate whatever ``Field`` tuple it
     is given — never a hardcoded list of the six known keys. A field added
     to the tuple must appear in the rendered rows with zero renderer changes
     (see ``test_extra_field_renders_without_renderer_changes``).
  2. **No secret leakage.** A masked field's raw value must never appear in
     any rendered line, in any mode (normal, cursor row, edit buffer).

Fixture values are placeholders only — never real tokens/emails/ids.

Run with ``uv run pytest tests/test_config_menu_render.py -q``.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from ai_accounts import _present, autoswitch, config_menu
from ai_accounts import config_schema as cs
from ai_accounts._present import _ANSI_RE, visible_len

FAKE_TOKEN = "12345:FAKE-TOKEN-PLACEHOLDER"


def _clean(lines: list[str]) -> list[str]:
    return [_ANSI_RE.sub("", line) for line in lines]


def _default_values() -> dict[str, object]:
    values = cs.defaults()
    values["telegram_bot_token"] = FAKE_TOKEN
    return values


# Every row the menu can highlight: (page, cursor, field), the main list first.
VIEWS = [
    (page, cursor, field)
    for page in (None, *dict.fromkeys(f.page for f in cs.FIELDS if f.page))
    for cursor, field in enumerate(config_menu.page_rows(cs.FIELDS, page))
]


class BoxIntegrityTests(unittest.TestCase):
    def test_all_lines_share_the_same_visible_width(self) -> None:
        lines = config_menu.render("ai-accounts config", cs.FIELDS, _default_values(), cursor=0)
        widths = {visible_len(line) for line in lines}
        self.assertEqual(len(widths), 1, f"inconsistent widths: {widths}")

    def test_top_and_bottom_borders_present(self) -> None:
        lines = _clean(config_menu.render("ai-accounts config", cs.FIELDS, _default_values(), cursor=0))
        top_left, _, bottom_left, _ = _present.corners()
        self.assertTrue(lines[0].startswith(top_left))
        self.assertTrue(lines[-1].startswith(bottom_left))
        self.assertIn("ai-accounts config", lines[0])

    def test_box_integrity_holds_with_cjk_value(self) -> None:
        fields = (
            cs.Field(key="label_cjk", type=str, default="", label="標籤", help="cjk test field"),
        )
        values = {"label_cjk": "測試值"}
        lines = config_menu.render("ai-accounts config", fields, values, cursor=0)
        widths = {visible_len(line) for line in lines}
        self.assertEqual(len(widths), 1, f"inconsistent widths under CJK: {widths}")

    def test_selecting_another_field_does_not_resize_the_box(self) -> None:
        widths = {
            visible_len(config_menu.render("t", cs.FIELDS, _default_values(), cursor=i)[0])
            for page, i, _ in VIEWS
            if page is None
        }
        self.assertEqual(len(widths), 1, f"cursor-dependent widths: {widths}")


class SchemaDrivenTests(unittest.TestCase):
    def test_every_field_gets_a_row(self) -> None:
        for page, _, field in VIEWS:
            lines = _clean(config_menu.render("t", cs.FIELDS, _default_values(), cursor=0, page=page))
            self.assertTrue(any(line[5:].startswith(field.label) for line in lines), f"missing row for {field.key}")
        self.assertEqual({field.key for _, _, field in VIEWS}, {field.key for field in cs.FIELDS})

    def test_extra_field_renders_without_renderer_changes(self) -> None:
        """Proves render() dispatches off the passed-in fields tuple, not a
        hardcoded list of the six known keys."""
        extra = cs.Field(
            key="seventh_key",
            type=str,
            default="",
            label="Seventh Setting",
            help="a field the renderer has never seen before",
        )
        fields = cs.FIELDS + (extra,)
        values = _default_values()
        values["seventh_key"] = "some-value"
        lines = _clean(config_menu.render("ai-accounts config", fields, values, cursor=0))
        joined = "\n".join(lines)
        self.assertIn("Seventh Setting", joined)
        self.assertIn("some-value", joined)


class CursorTests(unittest.TestCase):
    def test_cursor_marks_the_current_row_and_only_that_row(self) -> None:
        for page, cursor, field in VIEWS:
            with self.subTest(page=page, cursor=cursor):
                lines = _clean(config_menu.render("t", cs.FIELDS, _default_values(), cursor=cursor, page=page))
                marked = [line for line in lines if "❯" in line]  # ❯
                self.assertEqual(len(marked), 1)
                self.assertIn(field.label, marked[0])

    def test_non_cursor_rows_reserve_cursor_marker_space(self) -> None:
        lines = _clean(config_menu.render("t", cs.FIELDS, _default_values(), cursor=0))
        selected = next(line for line in lines if f"❯ {cs.FIELDS[0].label}" in line)
        unselected = [
            line
            for line in lines
            if line.startswith("│    ") and any(field.label in line for field in cs.FIELDS[1:])
        ]
        self.assertTrue(selected.startswith("│  ❯ "))
        self.assertEqual(len(unselected), len(config_menu.page_rows(cs.FIELDS)) - 1)


class UnsetValueTests(unittest.TestCase):
    def test_empty_string_value_renders_as_unset_not_blank(self) -> None:
        values = _default_values()
        values["telegram_chat_id"] = ""
        lines = _clean(config_menu.render("t", cs.FIELDS, values, cursor=0))
        chat_row = next(line for line in lines if "Telegram chat id" in line)
        self.assertIn("(unset)", chat_row)


class MaskingTests(unittest.TestCase):
    def test_raw_masked_value_never_appears_when_not_editing_it(self) -> None:
        """The previously-saved raw secret must never leak, regardless of
        cursor position — including while the masked row itself is being
        edited, since the buffer holds only the newly typed text (the stored
        secret is never seeded into it; see MaskedFieldEditTest)."""
        for page, cursor, _ in VIEWS:
            for editing in (False, True):
                lines = config_menu.render(
                    "t",
                    cs.FIELDS,
                    _default_values(),
                    cursor=cursor,
                    page=page,
                    editing=editing,
                    edit_buffer="unrelated-typed-text" if editing else "",
                )
                for line in lines:
                    self.assertNotIn(FAKE_TOKEN, line)

    def test_masked_field_shows_masked_form_via_schema(self) -> None:
        values = _default_values()
        lines = _clean(config_menu.render("t", cs.FIELDS, values, cursor=0))
        token_row = next(line for line in lines if "Telegram bot token" in line)
        expected = cs.format_value("telegram_bot_token", values["telegram_bot_token"])
        self.assertIn(expected, token_row)


class EditModeTests(unittest.TestCase):
    def test_edit_buffer_shown_on_cursor_row_when_editing(self) -> None:
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=1, editing=True, edit_buffer="55"
            )
        )
        row = next(line for line in lines if cs.FIELDS[1].label in line)
        self.assertIn("55", row)

    def test_an_emptied_numeric_buffer_shows_its_floor_not_a_blank_cell(self) -> None:
        # Calculator display: backspacing the threshold down to nothing reads
        # as 0 on the row itself, matching what the help line previews and
        # what Enter would commit — a blank cell reads as "no value".
        cursor = [f.key for f in cs.FIELDS].index("switch_when_used_pct")
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=cursor,
                editing=True, edit_buffer="",
            )
        )
        row = next(line for line in lines if cs.FIELDS[cursor].label in line)
        self.assertIn("0", row.split(cs.FIELDS[cursor].label)[1])

    def test_an_empty_buffer_on_a_text_field_stays_blank(self) -> None:
        # The floor-on-empty display is scoped to clamped numeric fields; a
        # free-text row must not sprout a "0" while being typed into.
        cursor = [f.key for f in cs.FIELDS].index("telegram_chat_id")
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=cursor,
                editing=True, edit_buffer="",
            )
        )
        row = next(line for line in lines if cs.FIELDS[cursor].label in line)
        self.assertNotIn("0", row.split(cs.FIELDS[cursor].label)[1])

    def test_edit_buffer_on_masked_field_never_echoes_the_secret(self) -> None:
        # Located by key, not by index: a field appended to the schema ahead of
        # it must not silently retarget this assertion at another row.
        cursor = [f.key for f in cs.FIELDS].index("telegram_bot_token")
        lines = _clean(
            config_menu.render(
                "t",
                cs.FIELDS,
                _default_values(),
                cursor=cursor,
                editing=True,
                edit_buffer="new-typed-secret",
            )
        )
        row = next(line for line in lines if cs.FIELDS[cursor].label in line)
        self.assertNotIn("new-typed-secret", "\n".join(lines))
        self.assertIn("*" * len("new-typed-secret"), row)


class LiveHelpPreviewTests(unittest.TestCase):
    """While editing the threshold, the help line previews the typed value —
    not just the last-committed one — so the "10% left" math updates as you
    type, before Enter commits anything."""

    KEY = "switch_when_used_pct"

    def setUp(self) -> None:
        self.cursor = [f.key for f in cs.FIELDS].index(self.KEY)

    def test_help_line_previews_the_in_progress_edit_buffer(self) -> None:
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=self.cursor,
                editing=True, edit_buffer="60",
            )
        )
        joined = "\n".join(lines)
        self.assertIn("60%", joined)
        self.assertIn("40%", joined)
        self.assertNotIn("90%", joined)
        self.assertNotIn("10%", joined)

    def test_help_line_previews_the_clamped_value_for_an_over_range_buffer(self) -> None:
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=self.cursor,
                editing=True, edit_buffer="999",
            )
        )
        joined = "\n".join(lines)
        self.assertIn("100%", joined)
        self.assertIn("0% quota left", joined)

    def test_help_line_previews_the_minimum_once_backspaced_to_empty(self) -> None:
        # Calculator-style: backspacing the buffer down to nothing previews
        # the field's floor (0), not the last-committed value and not a crash.
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=self.cursor,
                editing=True, edit_buffer="",
            )
        )
        joined = "\n".join(lines)
        self.assertIn("0% means", joined)
        self.assertIn("100% quota left", joined)
        self.assertNotIn("90%", joined)

    def test_help_line_falls_back_to_the_stored_value_for_a_not_yet_numeric_buffer(self) -> None:
        # Given: the buffer mid-typing a negative number — not parseable yet
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=self.cursor,
                editing=True, edit_buffer="-",
            )
        )
        joined = "\n".join(lines)
        # Then: the help line shows the last-committed (default) value rather
        # than crashing or showing nothing
        self.assertIn("90%", joined)
        self.assertIn("10%", joined)

    def test_help_line_falls_back_to_the_stored_value_when_the_buffer_is_non_numeric(self) -> None:
        lines = _clean(
            config_menu.render(
                "t", cs.FIELDS, _default_values(), cursor=self.cursor,
                editing=True, edit_buffer="abc",
            )
        )
        joined = "\n".join(lines)
        self.assertIn("90%", joined)
        self.assertIn("10%", joined)

    def test_help_line_matches_the_committed_value_when_not_editing(self) -> None:
        values = {**_default_values(), self.KEY: 60}
        lines = _clean(
            config_menu.render("t", cs.FIELDS, values, cursor=self.cursor)
        )
        joined = "\n".join(lines)
        self.assertIn("60%", joined)
        self.assertIn("40%", joined)


class ValidationErrorTests(unittest.TestCase):
    def test_error_message_rendered_as_its_own_line(self) -> None:
        lines = _clean(
            config_menu.render(
                "t",
                cs.FIELDS,
                _default_values(),
                cursor=1,
                editing=True,
                edit_buffer="abc",
                error="switch_when_used_pct must be an integer 0-100, got 'abc'",
            )
        )
        joined = "\n".join(lines)
        self.assertIn("must be an integer 0-100", joined)


class NarrowEditCursorBoundaryTests(unittest.TestCase):
    """Regression for a real off-by-one ``code-reviewer`` caught: in narrow
    mode, ``editing=True`` used to append the edit cursor's trailing ``_``
    AFTER wrapping the buffer to the row width, instead of reserving its
    column first. At an edit-buffer length that is an exact multiple of the
    row's wrap width, the last wrapped chunk already filled the budget, so
    appending ``_`` ran that one row a column past every other row's border.

    A 720-frame sweep of this same code path passed while the bug was live
    because it only ever exercised 0- or 1-character buffers — never long
    enough to reach a wrap boundary. This sweeps buffer lengths through
    several such boundaries (and their neighbors) instead, on a free-text
    field with no length limit of its own, so nothing but the renderer's own
    wrapping can produce the mismatch.
    """

    KEY = "telegram_chat_id"
    WIDTH = 40  # render()'s fixed narrow box width for this test

    def test_all_returned_lines_share_one_visible_width_across_a_wrap_sweep(self) -> None:
        cursor = [f.key for f in cs.FIELDS].index(self.KEY)
        values = _default_values()
        # 0..100 sweeps well past several wrap-boundary multiples for a
        # 40-column narrow box, catching the bug regardless of the exact
        # internal margin arithmetic (label width, marker column, etc.).
        for length in range(0, 101):
            edit_buffer = "x" * length
            with self.subTest(edit_buffer_length=length):
                lines = config_menu.render(
                    "t",
                    cs.FIELDS,
                    values,
                    cursor=cursor,
                    editing=True,
                    edit_buffer=edit_buffer,
                    mode="narrow",
                    width=self.WIDTH,
                )
                widths = {visible_len(line) for line in lines}
                self.assertEqual(
                    len(widths), 1, f"inconsistent widths at buffer length {length}: {widths}"
                )


class FooterTests(unittest.TestCase):
    def test_footer_lists_supported_keys(self) -> None:
        lines = _clean(config_menu.render("t", cs.FIELDS, _default_values(), cursor=0))
        joined = "\n".join(lines)
        for hint in ("select", "change", "edit/toggle", "save", "cancel", "quit"):
            self.assertIn(hint, joined)


class GroupingTests(unittest.TestCase):
    def test_switching_settings_are_grouped_and_explained(self) -> None:
        lines = _clean(config_menu.render("t", cs.FIELDS, _default_values(), cursor=0))
        joined = "\n".join(lines)
        self.assertIn("Automatic switching", joined)
        self.assertIn("↳ Switch at usage (%)", joined)
        self.assertIn("switch to the saved account with the most quota left", joined)

    def test_groups_selection_and_values_have_distinct_colors(self) -> None:
        lines = config_menu.render("t", cs.FIELDS, _default_values(), cursor=0)
        group = next(line for line in lines if "Automatic switching" in line)
        selected = next(line for line in lines if cs.FIELDS[0].label in line)
        value = next(line for line in lines if cs.FIELDS[1].label in line)
        self.assertIn(config_menu.MAGENTA, group)
        self.assertIn(config_menu.CYAN, selected)
        self.assertIn(config_menu.CYAN, value)


class TitleParamTests(unittest.TestCase):
    def test_title_is_a_parameter_not_hardcoded(self) -> None:
        for title in ("ai-accounts config", "codex-accounts config", "claude-accounts config"):
            with self.subTest(title=title):
                lines = _clean(config_menu.render(title, cs.FIELDS, _default_values(), cursor=0))
                self.assertIn(title, lines[0])
                self.assertNotIn("ai-accounts config" if title != "ai-accounts config" else "\0", lines[0])

    def test_default_ai_accounts_title_is_not_baked_into_lower_layer(self) -> None:
        lines = _clean(config_menu.render("codex-accounts config", cs.FIELDS, _default_values(), cursor=0))
        self.assertNotIn("ai-accounts config", "\n".join(lines))


class LivePreviewLayoutTests(unittest.TestCase):
    """The ``layout`` row live-previews like ``language`` does: cycling it in
    the (uncommitted) ``values`` dict reflows the box immediately, and an
    explicit ``mode=`` argument (what tests and a forced override use) always
    wins over whatever ``values["layout"]`` says."""

    def test_uncommitted_layout_value_narrow_vs_wide_produce_different_widths(self) -> None:
        narrow_values = {**_default_values(), "layout": "narrow"}
        wide_values = {**_default_values(), "layout": "wide"}
        narrow_width = visible_len(config_menu.render("t", cs.FIELDS, narrow_values, cursor=0)[0])
        wide_width = visible_len(config_menu.render("t", cs.FIELDS, wide_values, cursor=0)[0])
        self.assertNotEqual(narrow_width, wide_width)
        self.assertLess(narrow_width, wide_width)

    def test_explicit_mode_argument_overrides_the_uncommitted_layout_value(self) -> None:
        # values says narrow, but an explicit mode="wide" wins
        values = {**_default_values(), "layout": "narrow"}
        forced_wide = config_menu.render("t", cs.FIELDS, values, cursor=0, mode="wide")
        plain_wide = config_menu.render(
            "t", cs.FIELDS, {**_default_values(), "layout": "wide"}, cursor=0
        )
        self.assertEqual(
            visible_len(forced_wide[0]), visible_len(plain_wide[0])
        )

        # values says wide, but an explicit mode="narrow" wins
        values = {**_default_values(), "layout": "wide"}
        forced_narrow = config_menu.render("t", cs.FIELDS, values, cursor=0, mode="narrow")
        plain_narrow = config_menu.render(
            "t", cs.FIELDS, {**_default_values(), "layout": "narrow"}, cursor=0
        )
        self.assertEqual(
            visible_len(forced_narrow[0]), visible_len(plain_narrow[0])
        )


class LivePreviewAutoLayoutTests(unittest.TestCase):
    """Cycling the layout row to ``auto`` must live-preview the width-derived
    answer, in both directions. It did not: ``layout_mode`` used to cache the
    RESOLVED mode and only honour ``wide``/``narrow`` as an override, so
    ``auto`` fell through to whatever the first call had frozen — on-disk
    ``narrow`` + a 200-column terminal still previewed a 40-column box, and
    on-disk ``wide`` + a 40-column terminal still previewed 155."""

    def _box_width(self, layout: str, columns: str) -> int:
        with mock.patch.dict(os.environ, {"COLUMNS": columns}):
            _present.reset_layout_cache()
            values = {**_default_values(), "layout": layout}
            return visible_len(config_menu.render("t", cs.FIELDS, values, cursor=0)[0])

    def test_auto_follows_the_terminal_width_in_both_directions(self) -> None:
        # Both references are taken at 200 columns: wide clamps to the screen
        # (see ``TerminalClampTests``), so a wide box measured at 40 columns is
        # 40 too and could not tell the two modes apart.
        wide_reference = self._box_width("wide", columns="200")
        narrow_reference = self._box_width("narrow", columns="200")
        self.assertLess(narrow_reference, wide_reference)

        self.assertEqual(self._box_width("auto", columns="200"), wide_reference)
        self.assertEqual(
            self._box_width("auto", columns="40"), self._box_width("narrow", columns="40")
        )

    def test_auto_ignores_the_committed_on_disk_value(self) -> None:
        """``values`` is what the user is editing; disk is stale by definition
        mid-cycle. ``auto`` in ``values`` must beat either on-disk answer."""
        for on_disk in ("narrow", "wide"):
            with self.subTest(on_disk=on_disk), mock.patch.object(
                autoswitch, "load_config", return_value={"layout": on_disk}
            ):
                self.assertEqual(
                    self._box_width("auto", columns="200"), self._box_width("wide", columns="200")
                )
                self.assertEqual(
                    self._box_width("auto", columns="40"), self._box_width("narrow", columns="40")
                )

    def test_a_resize_between_two_renders_changes_the_box(self) -> None:
        """``run_menu`` calls ``render`` once per keystroke for the life of the
        session — two renders at two widths, one process, no cache reset."""
        with mock.patch.object(autoswitch, "load_config", return_value={"layout": "auto"}):
            values = _default_values()
            with mock.patch.dict(os.environ, {"COLUMNS": "200"}):
                _present.reset_layout_cache()
                first = visible_len(config_menu.render("t", cs.FIELDS, values, cursor=0)[0])
            with mock.patch.dict(os.environ, {"COLUMNS": "30"}):
                second = visible_len(config_menu.render("t", cs.FIELDS, values, cursor=0)[0])
        self.assertGreater(first, second)


class FieldPreviewTests(unittest.TestCase):
    """A field declaring ``Field.preview`` gets its demo painted under the rows
    while it is selected — the ``table_style`` row's live sample table."""

    def _lines(self, key: str, value: object = None) -> list[str]:
        values = _default_values()
        cursor = next(i for i, f in enumerate(cs.FIELDS) if f.key == key)
        if value is not None:
            values[key] = value
        return _clean(config_menu.render("t", cs.FIELDS, values, cursor=cursor))

    def test_demo_shows_only_on_the_previewing_row(self) -> None:
        self.assertTrue(any("ACCOUNT" in line for line in self._lines("table_style")))
        self.assertFalse(any("ACCOUNT" in line for line in self._lines("layout")))

    def test_demo_follows_the_value_being_cycled_not_the_one_on_disk(self) -> None:
        with mock.patch.object(autoswitch, "load_config", return_value={"table_style": "modern"}):
            _present.reset_layout_cache()
            classic = "\n".join(self._lines("table_style", "classic"))
        self.assertIn("┌──", classic)
        self.assertNotIn("╭──", classic)
        modern = "\n".join(self._lines("table_style", "modern"))
        self.assertIn("╭──", modern)

    def test_box_integrity_holds_with_the_demo(self) -> None:
        for style in ("modern", "classic"):
            for mode in ("wide", "narrow"):
                with self.subTest(style=style, mode=mode):
                    values = _default_values()
                    values["table_style"] = style
                    cursor = next(
                        i for i, f in enumerate(cs.FIELDS) if f.key == "table_style"
                    )
                    lines = config_menu.render("t", cs.FIELDS, values, cursor, mode=mode)
                    widths = {visible_len(line) for line in lines}
                    self.assertEqual(len(widths), 1, f"inconsistent widths: {widths}")

    def test_demo_fills_the_gutter_without_resizing_the_box(self) -> None:
        """It is drawn in space the box already had: same line count, same
        width as any other row's frame."""
        plain = config_menu.render("t", cs.FIELDS, _default_values(), cursor=0, mode="wide")
        cursor = next(i for i, f in enumerate(cs.FIELDS) if f.key == "table_style")
        with_demo = config_menu.render(
            "t", cs.FIELDS, _default_values(), cursor=cursor, mode="wide"
        )
        self.assertEqual(len(plain), len(with_demo))
        self.assertEqual(visible_len(plain[0]), visible_len(with_demo[0]))
        self.assertTrue(any("ACCOUNT" in line for line in _clean(with_demo)))

    def test_narrow_stacks_the_demo_under_the_rows(self) -> None:
        """No gutter at phone width — the fallback placement is the only one
        narrow mode can take, so it must still show the demo."""
        cursor = next(i for i, f in enumerate(cs.FIELDS) if f.key == "table_style")
        lines = _clean(
            config_menu.render("t", cs.FIELDS, _default_values(), cursor=cursor, mode="narrow")
        )
        demo_row = next(i for i, line in enumerate(lines) if "ACCOUNT" in line)
        style_row = next(i for i, line in enumerate(lines) if "Table style" in line)
        self.assertGreater(demo_row, style_row)

    def test_a_field_without_a_preview_renders_nothing_extra(self) -> None:
        field = cs.Field(key="plain", type=str, default="", label="Plain", help="no demo")
        self.assertEqual(field.display_preview("x"), [])


class TerminalClampTests(unittest.TestCase):
    """The wide box grows to fit its content, but never past the screen.

    It used to grow unclamped: the longest English help string is ~200 columns,
    so on a normal terminal every row of the box wrapped onto a second physical
    row. ``run_menu``'s in-place repaint counts LOGICAL lines, so the cursor-up
    step then landed mid-frame and the previous frame stayed on screen — most
    visibly when switching the language row, where the shorter Traditional
    Chinese frame did fit and left the wrapped English one above it.
    """

    def _frames(self, columns: str, pages=(None, "cli_update")):
        with mock.patch.dict(os.environ, {"COLUMNS": columns}):
            _present.reset_layout_cache()
            for language in ("en", "zh-TW"):
                values = {**_default_values(), "language": language, "layout": "wide"}
                for page, cursor, _ in VIEWS:
                    if page in pages:
                        yield language, cursor, config_menu.render("t", cs.FIELDS, values, cursor=cursor, page=page)

    def test_wide_box_never_exceeds_the_terminal_width(self) -> None:
        for columns in ("60", "80", "100", "120", "200"):
            for language, cursor, lines in self._frames(columns):
                with self.subTest(columns=columns, language=language, cursor=cursor):
                    widths = {visible_len(line) for line in lines}
                    self.assertEqual(len(widths), 1, f"inconsistent widths: {widths}")
                    self.assertLessEqual(widths.pop(), int(columns))

    def test_language_switch_keeps_one_box_width(self) -> None:
        """The two languages must render the same box, or the repaint of the
        narrower one cannot cover the wider one it replaces."""
        for columns in ("80", "100", "120"):
            widths = {
                visible_len(lines[0]) for _, _, lines in self._frames(columns, pages=(None,))
            }
            with self.subTest(columns=columns):
                self.assertEqual(len(widths), 1, f"language/cursor resized the box: {widths}")

    def test_clamped_help_wraps_instead_of_being_dropped(self) -> None:
        long_help = next(f for f in cs.FIELDS if f.key == "table_style")
        cursor = [f.key for f in cs.FIELDS].index(long_help.key)
        with mock.patch.dict(os.environ, {"COLUMNS": "100"}):
            _present.reset_layout_cache()
            lines = _clean(
                config_menu.render(
                    "t", cs.FIELDS, {**_default_values(), "layout": "wide"}, cursor=cursor
                )
            )
        # Wrapped across rows, so the text is only contiguous once the box
        # borders and padding are stripped and the rows are rejoined.
        joined = " ".join(line.strip("│ ") for line in lines)
        self.assertIn(long_help.help.split(":")[0], joined)
        self.assertIn(long_help.help.split()[-1], joined)


class PurityTests(unittest.TestCase):
    def test_render_is_pure_no_stdout_no_tty_checks(self) -> None:
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            result = config_menu.render("t", cs.FIELDS, _default_values(), cursor=0)
        self.assertEqual(buf.getvalue(), "")
        self.assertIsInstance(result, list)
        self.assertTrue(all(isinstance(line, str) for line in result))


if __name__ == "__main__":
    unittest.main()
