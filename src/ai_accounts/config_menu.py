"""Interactive config menu: pure renderer + pure state machine + thin shell.

Canonical here (rendering half): :func:`render`, turning menu state (a schema-driven
field list, current values, cursor position, and optional edit/error state)
into a bordered ``list[str]`` of display lines. **Output-pure** — no
``print``, no ``sys.stdout``, no ``isatty`` checks, no cursor-movement
escapes: every behavior here is a plain ``render(...) -> list`` call a test can
assert on directly. It does *read* the terminal width (via
:func:`ai_accounts._present.layout_mode`, which under ``auto`` calls
``os.get_terminal_size`` — or just ``COLUMNS``) to pick wide vs narrow, so a
test that wants a specific layout either passes ``mode=`` (which always wins,
no terminal involved) or sets ``COLUMNS``; nothing else needs a terminal
mocked.

Schema-driven, not key-driven: :func:`render` iterates whatever ``Field``
tuple it is given (normally :data:`ai_accounts.config_schema.FIELDS`) — there is
no per-key ``if``/``elif`` chain and no hardcoded list of the six known keys.
Masking is entirely delegated to :mod:`ai_accounts.config_schema`
(``format_value``/``mask_secret``); this module never re-implements or
second-guesses a mask decision, and never prints a masked field's raw value.

Column alignment uses :func:`ai_accounts._present.visible_len` (ANSI-stripped,
East-Asian-width aware), not ``len()`` — a CJK label or a colored value would
otherwise shift the box. The bordered look mirrors
:func:`ai_accounts._present.panel`, but ``panel()`` prints and cannot express a
highlighted cursor row or an edit-buffer/error variant, so this module builds
its own border logic alongside it rather than forcing those needs through a
print-only helper.

**Secret input:** masked fields display only stars while being edited.
The numbered fallback uses ``getpass`` and refuses input if echo cannot be
disabled, so terminal recordings do not capture newly entered secrets.

**Data-loss rule — a masked row never round-trips its own value.** Opening a
masked field seeds the edit buffer EMPTY, never ``field.format(current)``:
``format`` returns the *mask* for a secret, so a prefilled buffer plus a
"looks fine, Enter" would commit ``********WXYZ`` as the new token and
silently destroy it. The empty buffer therefore means "type a new value",
and the two ways out both preserve what is stored:

* **Enter on an empty buffer CANCELS** (leaves the saved secret untouched)
  rather than writing ``""`` — blanking a token by pressing Enter twice is
  the same silent destruction in a different costume. There is deliberately
  NO bare-Enter path to clear a secret; ``config set telegram_bot_token ""``
  is the explicit, typed-out way to do that.
* **Escape cancels** as it does everywhere else.

**Autosave.** There is no save key: every committed change is persisted the
moment it happens, through :class:`_Saver`, which writes on a background
thread so a keypress never waits on the disk. Pending updates merge into one
dict drained by at most one worker at a time, so a rapid re-toggle of the same
row cannot land out of order, and :meth:`_Saver.close` flushes before
:func:`run_menu` returns. A failed write is reported on the menu's error line
(and on stderr at exit) while the in-memory value stays on screen — the user
sees both what they chose and that it did not land.

**Data-loss rule — a save writes only the keys the user touched.** ``values``
is a snapshot taken when the menu opened, so posting all of it to
``save_config`` (whose merge is ``{**on_disk, **updates}``) would make that
stale snapshot beat every concurrent write — another terminal's freshly-set
``telegram_bot_token`` would silently revert to the one the session started
with. :class:`MenuState` therefore carries ``touched``, updated only where a
value actually changes, and :func:`_save` passes that subset. Side benefit: an
untouched key is never written, so the six defaults stop being materialised
into the file on every save. :func:`fallback_menu` already saved a single key
and needs nothing.

The same rule applies in :func:`fallback_menu` (a blank answer for a masked
field keeps the current value, and its prompt says so) — one root cause, both
call sites. Non-masked fields still prefill from ``field.format``, which is
lossless for bools/ints/plain strings and so cannot corrupt anything.

Canonical here (behavioural half): :class:`MenuState` + :func:`step`, the
**pure** ``(state, KeyEvent) -> state`` transition every behaviour test drives
from a fake key iterator; :func:`run_menu`, the thin terminal shell around it
(raw mode, in-place redraw, autosave through :class:`_Saver`); the non-TTY numbered
fallback; and :func:`cmd_config`, the ONE entry point all six CLIs delegate
to for the menu, the scriptable ``config get`` / ``config set`` forms, and the
``config export`` / ``config import`` pair that moves settings between
machines (:func:`cmd_config_export` / :func:`cmd_config_import`).

**Secrets never travel.** An export omits every ``masked`` field and an import
refuses to write one, both read off the schema rather than a key list here —
and both say so on every run, since a silently secret-less backup is how
someone restores settings and wonders why notifications stopped. An import is
all-or-nothing (one invalid value aborts before the first write) for the same
data-loss reason the menu's masked rows never round-trip: a half-applied
config is worse than a rejected one.

Delegated elsewhere: key decoding, raw mode and the "is a menu even possible"
check (:mod:`ai_accounts._keyreader`); reading/writing the config file
(:mod:`ai_accounts.autoswitch` — ``load_config``/``save_config``/``masked_config``,
never a direct write from here); per-key types, parsing, ranges and masking
(:mod:`ai_accounts.config_schema`); colors and ``log_*``
(:mod:`ai_accounts._utils`).

Schema-driven, no per-key branching anywhere: whether a row is *typed* or
*cycled* comes from the descriptor (``choices``, or ``type is bool``), and
validation is ``Field.parse``. Appending a 7th field to
``config_schema.FIELDS`` needs no change here — see
``tests/test_config_menu.py::SeventhFieldTest``.

**Pages.** A field that names a ``page`` is not on the main list: it lives one
level down, behind the row whose key it names. That row is still a switch
(←→/Space); Enter opens it. Every function here takes ALL the fields and picks
the visible ones with :func:`page_rows`; a cursor is an index into those.

**Deliberate decisions, recorded so they read as choices:**

* *Every change saves itself* — there is no ``s`` key, so quitting can no
  longer discard anything. What used to be a save-then-quit dance is now one
  keypress, and the only state that survives a quit unsaved is a change whose
  write actually failed, which is reported rather than silently dropped.
* *``d`` resets the highlighted field to its default, but only after a
  ``y``* — same reasoning ``D`` already uses: a stray keypress must not be
  able to blank a stored token, so the prompt names the field (and the
  default it would land on) and the value stays untouched until the
  confirmation arrives, and *any* other key cancels (cancel is the safe
  default). It is a no-op (no prompt, no touch, no write) when the row is
  already at its default — there is nothing to confirm. ``D`` resets every
  declared field to its default, the same way, at the whole-config scope.
  Both write the defaults like any other change: through the same
  touched-keys path, so a key this ai-accounts knows nothing about is still
  left alone in the file.
* *``config set`` echoes a masked value for a masked key* — the only byte
  divergence from the legacy ``ai_accounts`` block, which echoed the raw
  token back. Every other key, including the ``True``/``False`` Python repr
  of booleans, is echoed byte-identically.
* *The non-TTY fallback exits 0 on immediate EOF* (piped/empty stdin): it has
  already printed the full config listing, which is the whole answer for a
  non-interactive caller — nothing failed, so nothing should look like it did.
  An invalid *choice* still exits 1, matching ``_present.choose_profile``.
* *``_present.choose_profile`` is not reused* for that fallback: its header and
  prompt are account-flavored and hardcoded ("Choose a … profile:", "Select
  account number:"), which would read as a bug on a settings list. The shared
  part — numbered rows, ``input()`` wrapped against ``EOFError``/
  ``KeyboardInterrupt``, invalid input to exit 1 — is followed exactly.
"""

from __future__ import annotations

import contextlib
import getpass
import importlib
import io
import json
import subprocess
import sys
import threading
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import _keyreader as kr
from . import _present, autoswitch, config_schema, i18n
from ._present import elide, strip_ansi, visible_len, wrap
from ._utils import (
    BOLD,
    CYAN,
    DIM,
    GREEN,
    MAGENTA,
    RED,
    RESET,
    YELLOW,
    log_green,
    log_red,
    log_yellow,
    package_version,
)

_CURSOR_MARK = "❯ "
_NO_CURSOR_MARK = "  "
_UNSET_EN = "(unset)"
_FOOTER_HINT_EN = (
    "↑↓ select · ←→ change · ⏎ edit/toggle/open › · d reset · D reset all · Esc cancel"
    " · q/Ctrl+C quit · saves as you go"
)
_PAGE_HINT_EN = (
    "↑↓ select · ←→/Space/⏎ change · d reset · D reset this page · q/Esc back · Ctrl+C quit · saves as you go"
)
_RESET_CONFIRM_EN = "Reset ALL settings to their defaults? [y/N]"
_RESET_PAGE_CONFIRM_EN = "Reset everything on this page to its default? [y/N]"
_RESET_FIELD_CONFIRM_EN = 'Reset "{label}" to {value}? [y/N]'
_SCHEDULE_CONFIRM_EN = "This is on, but not scheduled on this computer yet. Schedule it now? [y/N]"
_MIN_WIDTH = 40


def _save_config(updates: dict) -> None:
    """Save only config values; OS setup is an explicit, one-time action.

    Two exceptions. An already-installed timer is re-registered when a
    ``reregisters_timer`` value (its interval) actually changes, since the OS
    scheduler keeps running the interval it was registered with. And saving a
    ``syncs_job`` value makes the job of the module it names match the settings.
    A scheduler that refuses is a ``ValueError``, which every caller shows; the
    value itself is saved by then.
    """
    timer_keys = [f.key for f in config_schema.FIELDS if f.reregisters_timer and f.key in updates]
    before = autoswitch.load_config() if timer_keys else {}
    autoswitch.save_config(updates)
    try:
        if any(updates[k] != before.get(k) for k in timer_keys):
            from . import autoswitch_timer

            if autoswitch_timer.status() == "installed":
                autoswitch_timer.install()
        for module in dict.fromkeys(f.syncs_job for f in config_schema.FIELDS if f.syncs_job and f.key in updates):
            _job_module(module).sync()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            i18n.t("error.scheduler", default="saved, but the OS scheduler refused: {error}", error=exc)
        ) from exc


def _job_module(name: str):
    """The module a ``syncs_job`` field names, imported only when its job is needed."""
    return importlib.import_module(f".{name}", __package__)


def _unscheduled(field: config_schema.Field, values: Mapping[str, object]) -> bool:
    """Whether *field* is a switch that is on while the OS job it drives is missing."""
    if not (field.syncs_job and field.type is bool and values.get(field.key, field.default) is True):
        return False
    from . import autoswitch_timer

    try:
        return autoswitch_timer.status(_job_module(field.syncs_job).JOB) != "installed"
    except (OSError, subprocess.SubprocessError):
        return False  # cannot tell; `doctor` reports the probe's own failure


def page_rows(fields: Sequence[config_schema.Field], page: str | None = None) -> list[config_schema.Field]:
    """The rows of the main list, or of *page*: its own switch, then what it holds."""
    if page is None:
        return [f for f in fields if f.page is None]
    return [f for f in fields if f.key == page] + [f for f in fields if f.page == page]


def _page_summary(
    field: config_schema.Field, fields: Sequence[config_schema.Field], values: Mapping[str, object]
) -> str:
    """What the main list adds to a row that opens a page: how many of its switches are on."""
    inside = [f for f in fields if f.page == field.key]
    if not inside:
        return ""
    switches = [f for f in inside if f.type is bool]
    if not switches or not values.get(field.key, field.default):
        return " ›"
    on = sum(values.get(f.key, f.default) is True for f in switches)
    return f" · {on}/{len(switches)} ›"


class _Saver:
    """Persist config updates off the key loop.

    Autosave fires on every committed change, so the write must not sit in
    front of the next keypress. Updates are merged into one pending dict that
    at most one worker thread drains at a time: single worker ⇒ writes happen
    in the order they were submitted, so toggling a row twice quickly cannot
    leave the older value on disk. A failure is remembered (not retried) for
    the menu to show, and :meth:`close` flushes before the menu returns, so a
    change is on disk by the time the process moves on.

    What a save says on stderr is collected as a warning for the menu to show:
    printed over the frame, it would move the cursor and every later repaint
    would leave the top of the previous frame behind.
    """

    def __init__(self, save: Callable[[dict], None] = _save_config) -> None:
        self._save = save
        self._pending: dict = {}
        self._error: str | None = None
        self._warning: str | None = None
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def submit(self, updates: dict) -> None:
        """Queue *updates*; returns immediately. Empty updates are a no-op."""
        if not updates:
            return
        with self._lock:
            self._pending.update(updates)
            if self._worker is not None:
                return  # a live worker will pick this batch up
            self._worker = threading.Thread(target=self._drain, daemon=True)
            self._worker.start()

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    # Clear the handle under the same lock `submit` takes, so a
                    # batch queued as this worker exits always starts a new one
                    # instead of being stranded behind a dying thread.
                    self._worker = None
                    return
                batch, self._pending = self._pending, {}
            said = io.StringIO()
            try:
                with contextlib.redirect_stderr(said):
                    self._save(batch)
            except (ValueError, OSError) as exc:
                # A pre-existing invalid value elsewhere in the stored config
                # (e.g. a hand-edited "notify") poisons every rewrite, and a
                # read-only HOME raises OSError. Neither may kill the menu.
                with self._lock:
                    self._error = str(exc)
            # One line without its own marker: the frame wraps it and adds one.
            if warning := " ".join(strip_ansi(said.getvalue()).replace("⚠️", "").split()):
                with self._lock:
                    self._warning = warning

    def take_error(self) -> str | None:
        """The last failure, cleared — so one bad write is reported once."""
        with self._lock:
            error, self._error = self._error, None
        return error

    def take_warning(self) -> str | None:
        """What the last saves said on stderr, cleared like :meth:`take_error`."""
        with self._lock:
            warning, self._warning = self._warning, None
        return warning

    def close(self, timeout: float = 5.0) -> str | None:
        """Wait for queued writes, then hand back any failure they hit."""
        with self._lock:
            worker = self._worker
        if worker is not None:
            worker.join(timeout)
        return self.take_error()


def _value_parts(
    field: config_schema.Field, value: object, lang: str | None = None
) -> tuple[str, str]:
    """*value* as ``(plain text, color)`` — the split :func:`_format_value`
    glues back together.

    Kept apart because ``_present.wrap`` measures ANSI escapes but does not
    re-emit the active one on the line it breaks onto: the narrow renderer
    therefore wraps the *text* and re-applies the *color* per line, instead of
    wrapping an already-colored string and losing the color halfway down.
    """
    if value == "":
        return i18n.t("menu.unset", lang=lang, default=_UNSET_EN), DIM
    # ``field.format`` directly (not ``config_schema.format_value(key, ...)``)
    # since *field* may not be registered in the global FIELDS tuple — the
    # renderer is schema-driven off whatever tuple it's handed, not a lookup
    # keyed on the canonical registry.
    rendered = field.display_value(value, lang)
    if field.masked:
        return rendered, YELLOW
    if isinstance(value, bool):
        return rendered, GREEN if value else DIM
    return rendered, CYAN


def _format_value(
    field: config_schema.Field, value: object, lang: str | None = None, *, inactive: bool = False
) -> str:
    """*value* rendered for display, honouring the field's masked flag and
    turning an empty string into a visibly-dimmed ``(unset)`` rather than a
    blank cell that reads as a rendering bug."""
    text, color = _value_parts(field, value, lang)
    return f"{DIM if inactive else color}{text}{RESET}"


def _field_default_display(field: config_schema.Field, lang: str | None = None) -> str:
    """*field*'s default as shown in the single-field reset-confirm prompt —
    the same "(unset)" spelling an empty value gets everywhere else in the
    menu (a masked field's empty default included, since ``display_value``
    would otherwise hand back an empty string that reads as a rendering bug)."""
    if field.default == "":
        return i18n.t("menu.unset", lang=lang, default=_UNSET_EN)
    return field.display_value(field.default, lang)


def _empty_buffer_value(field: config_schema.Field) -> object | None:
    """What an empty edit buffer stands for on *field*, or ``None`` if empty
    is not a value there.

    Calculator-style: a clamped numeric field backspaced down to nothing
    reads as its floor — shown as that number on the row, previewed in the
    help line, and committed on Enter. One helper, so those three sites
    cannot drift apart. A free-text field keeps empty meaning *cleared*, and
    a masked one keeps empty meaning *cancel*, so both answer ``None``.
    """
    if field.clamp and field.minimum is not None:
        return field.minimum
    return None


def _shown_buffer(field: config_schema.Field, edit_buffer: str) -> str:
    """The in-progress edit buffer, fully hidden for secret fields.

    An emptied numeric buffer displays the value it stands for (0) instead of
    an empty cell, so the row agrees with the help line and with what Enter
    commits. The buffer itself stays empty, so the next digit typed replaces
    this 0 rather than following it.
    """
    if edit_buffer:
        return "*" * len(edit_buffer) if field.masked else edit_buffer
    empty_value = _empty_buffer_value(field)
    return "" if empty_value is None else field.format(empty_value)


def _field_row(
    field: config_schema.Field,
    value: object,
    *,
    is_cursor: bool,
    label_width: int,
    editing: bool,
    edit_buffer: str,
    lang: str | None = None,
    remark: str = "",
    inactive: bool = False,
) -> str:
    """The wide row: ``label`` padded to a shared column, then its value and a
    dim *remark*. An *inactive* value is dim too: its page is switched off."""
    marker = f"{CYAN}{_CURSOR_MARK}{RESET}" if is_cursor else _NO_CURSOR_MARK
    label = field.display_label(lang)
    pad = " " * (label_width - visible_len(label))
    if is_cursor and editing:
        value_text = f"{MAGENTA}{_shown_buffer(field, edit_buffer)}{RESET}_"
    else:
        value_text = _format_value(field, value, lang=lang, inactive=inactive)
        if remark:
            value_text += f"{DIM}{remark}{RESET}"
    label_text = f"{CYAN}{BOLD}{label}{RESET}" if is_cursor else label
    return f"{marker}{label_text}{pad}  {value_text}"


def _wrapped(text: str, color: str, width: int) -> list[str]:
    """*text* wrapped to *width* visible columns, each part re-colored — the
    narrow counterpart of a single colored body line."""
    return [f"{color}{part}{RESET}" if part else "" for part in wrap(text, width)]


def _field_rows_narrow(
    field: config_schema.Field,
    value: object,
    *,
    is_cursor: bool,
    editing: bool,
    edit_buffer: str,
    lang: str | None,
    width: int,
    remark: str = "",
    inactive: bool = False,
) -> list[str]:
    """The narrow row: label on its own line, value indented beneath it.

    ``_field_row`` pads every label out to the widest one so the values line
    up in a column; at phone width that column alone can outrun the whole
    budget, so here the two halves stack and each wraps to *width*.
    """
    label = field.display_label(lang)
    if is_cursor and editing:
        text, color, suffix = _shown_buffer(field, edit_buffer), MAGENTA, "_"
    else:
        text, color = _value_parts(field, value, lang)
        color = DIM if inactive else color
        suffix = ""

    rows: list[str] = []
    for index, part in enumerate(wrap(label, width - 2)):
        marker = f"{CYAN}{_CURSOR_MARK}{RESET}" if is_cursor and not index else _NO_CURSOR_MARK
        rows.append(f"{marker}{CYAN}{BOLD}{part}{RESET}" if is_cursor else f"{marker}{part}")
    # The edit cursor is appended AFTER wrapping, so its column has to be
    # reserved BEFORE: a chunk that exactly filled the budget would otherwise
    # push that one row a column past the border every other row respects.
    chunks = wrap(text, width - 4 - visible_len(suffix))
    for index, part in enumerate(chunks):
        tail = suffix if index == len(chunks) - 1 else ""
        rows.append(f"    {color}{part}{RESET}{tail}")
    if remark and not (is_cursor and editing):
        if visible_len(rows[-1]) + visible_len(remark) <= width:
            rows[-1] += f"{DIM}{remark}{RESET}"
        else:
            rows.extend(f"    {part}" for part in _wrapped(remark.strip(), DIM, width - 4))
    return rows


_DEMO_GUTTER = 3


def _with_demo(
    body: list[str],
    field_rows: list[str],
    demo: list[str],
    *,
    inner: int,
    narrow: bool,
) -> list[str]:
    """*body* with *demo* placed beside the field rows, or beneath them.

    The settings list is a narrow column of ``label  value`` rows inside a box
    whose width is set by the longest help text, so there is a tall empty
    gutter to its right — the demo goes THERE whenever it fits, which keeps the
    box exactly the size it already was: moving the cursor onto a previewing
    row then adds nothing to the frame, it only fills space that was blank.

    It falls back to stacking the demo under the rows when the gutter cannot
    host it — narrow mode (there is no gutter at phone width), a demo taller
    than the list, or one too wide for the room left over. Both placements are
    load-bearing: the fallback is the only one narrow mode ever takes.

    ``inner`` is the already-decided content width, so neither placement can
    change it: this function only ever writes into space the box already has.
    """
    widest = max(visible_len(line) for line in demo)
    column = max((visible_len(line) for line in field_rows), default=0) + _DEMO_GUTTER
    if not narrow and len(demo) <= len(field_rows) and column + widest <= inner - 2:
        merged = list(body)
        for offset, line in enumerate(demo):
            index = 1 + offset  # body[0] is the blank line above the first row
            merged[index] += " " * (column - visible_len(merged[index])) + line
        return merged
    if widest > inner - 2:
        return body  # no room in either placement; the help text still explains it
    stacked = list(body)
    stacked[1 + len(field_rows) : 1 + len(field_rows)] = ["", *demo]
    return stacked


def render(
    title: str,
    fields: Sequence[config_schema.Field],
    values: Mapping[str, object],
    cursor: int,
    *,
    page: str | None = None,
    editing: bool = False,
    edit_buffer: str = "",
    error: str | None = None,
    warning: str | None = None,
    confirm_reset: bool = False,
    confirm_reset_field: str | None = None,
    confirm_schedule: bool = False,
    width: int | None = None,
    mode: str | None = None,
) -> list[str]:
    """Render one frame of the config menu as a ``list[str]`` — no I/O.

    ``fields`` is normally :data:`config_schema.FIELDS`, passed explicitly
    (rather than defaulted) so callers — and tests — can prove the renderer
    is schema-driven by handing it an extended tuple. ``page`` picks which of
    them are visible and ``cursor`` is the index of the highlighted row among
    those (see :func:`page_rows`). When ``editing`` is true,
    that row shows ``edit_buffer`` (the in-progress typed value) instead of
    its stored value. ``error``, if given, is shown as its own line — for
    displaying a ``config_schema.parse_value`` ``ValueError`` message;
    ``warning`` is the same for a save that worked but had something to say.
    ``confirm_reset`` adds the yellow "reset everything?" prompt line, so the
    ``D`` key visibly waits for a ``y`` instead of acting on the spot.
    ``confirm_reset_field``, a field key or ``None``, adds the equivalent
    per-field prompt — naming that field and the default it would land on —
    so ``d`` waits for a ``y`` the same way. ``confirm_schedule`` asks whether
    to register the page's missing OS job.

    ``mode`` picks the layout and defaults to :func:`_present.layout_mode`
    seeded with ``values.get("layout")`` — an in-progress, uncommitted cycle of
    the layout row reflows the box immediately, same as ``lang`` below; an
    explicit ``mode`` still overrides both. That lookup is the one thing this
    function reads from outside its arguments, and under ``auto`` it measures
    the terminal width — so ``render`` follows a resize, and cycling the layout
    row to ``auto`` previews the width-derived answer. It still writes nothing:
    no ``print``, no stdout, no cursor escapes.

    ``width`` means the opposite thing in each mode, because the two modes
    have opposite problems. Wide grows to fit its content, so ``width`` is a
    *minimum* there (its long-standing behaviour, unchanged). Narrow's whole
    job is to not exceed the screen, so ``width`` is the *exact* box width
    there, overriding :func:`_present.narrow_width`.
    """
    # Read the layout off the values being EDITED, not off disk: cycling the
    # layout row has to reflow the box right away, before the user commits it
    # with `s` — same reasoning as `lang` below. An explicit `mode` (tests
    # pinning "wide"/"narrow") still wins outright, same as `_present`'s own
    # `mode or layout_mode()` call sites.
    narrow = (mode or _present.layout_mode(values.get("layout"))) == "narrow"
    # Read the language off the values being EDITED, not off disk: cycling the
    # language row has to repaint the menu in that language right away, before
    # the user commits it with `s`.
    lang = i18n.resolve_language(values.get("language", i18n.AUTO))
    rows = page_rows(fields, page)
    if page is not None and rows:
        label = rows[0].display_label(lang)
        title = f"‹ {label}" if narrow else f"{title} › {label}"
    inner = text_width = 0
    if narrow:
        # `_MIN_WIDTH` is a floor that only ever grows the box; the terminals
        # this mode targets are ~30-45 columns, so here the budget replaces it
        # outright rather than being max()-ed against it.
        total = max(width if width is not None else _present.narrow_width(), 12)
        inner = total - 2
        text_width = inner - 2
        title = elide(title, inner - 3)
    label_width = max((visible_len(f.display_label(lang)) for f in rows), default=0)
    # Wide enough for either state of a switch, so the notes beside them line up.
    noted_width = max(
        (visible_len(f.display_value(v, lang)) for f in rows if f.note for v in _cycle_options(f) or ()), default=0
    )
    field_rows: list[str] = []
    # A page is already named in the title; its own group heading would repeat the main list.
    previous_group: str | None = rows[0].group if page is not None and rows else None
    for index, field in enumerate(rows):
        if field.group != previous_group and field.group is not None:
            group = field.display_group(lang)
            if narrow:
                field_rows.extend(_wrapped(group, f"{MAGENTA}{BOLD}", text_width))
            else:
                field_rows.append(f"{MAGENTA}{BOLD}{group}{RESET}")
        value = values.get(field.key, field.default)
        inactive = page is not None and field.key != page and not values.get(page, True)
        remark = "" if page is not None else _page_summary(field, fields, values)
        if field.note and (note := field.note(lang)):
            shown = visible_len(field.display_value(value, lang))
            remark = " " * (max(noted_width - shown, 0) + 2) + note
        if narrow:
            field_rows.extend(
                _field_rows_narrow(
                    field,
                    value,
                    is_cursor=(index == cursor),
                    editing=editing,
                    edit_buffer=edit_buffer,
                    lang=lang,
                    width=text_width,
                    remark=remark,
                    inactive=inactive,
                )
            )
        else:
            field_rows.append(
                _field_row(
                    field,
                    value,
                    is_cursor=(index == cursor),
                    label_width=label_width,
                    editing=editing,
                    edit_buffer=edit_buffer,
                    lang=lang,
                    remark=remark,
                    inactive=inactive,
                )
            )
        previous_group = field.group

    body = ["", *field_rows]
    demo: list[str] = []
    # Trailing lines as (text, color) rather than pre-colored strings: narrow
    # has to wrap the text and re-apply the color per line (see ``_wrapped``).
    notes: list[tuple[str, str]] = []
    if rows:
        cursor_field = rows[cursor]
        cursor_value = values.get(cursor_field.key, cursor_field.default)
        if editing:
            # Preview the value being typed, not just the last-committed one,
            # so e.g. the threshold's "X% left" math updates keystroke by
            # keystroke. A buffer that isn't parseable yet (a bare "-",
            # mid-typo) falls back to the committed value rather than
            # erroring — this is a preview, not a commit. Backspacing a
            # clamped numeric field down to nothing is calculator-style: it
            # previews the floor, not the old value (see `_step_editing`,
            # which commits the same way on Enter).
            try:
                cursor_value = cursor_field.parse(edit_buffer)
            except ValueError:
                empty_value = _empty_buffer_value(cursor_field)
                if not edit_buffer and empty_value is not None:
                    cursor_value = empty_value
        notes.append((cursor_field.display_help(lang, value=cursor_value), DIM))
        # A visual setting is judged by looking, not by reading: the selected
        # field's own demo (schema-declared, see `Field.preview`) is drawn in
        # the value being CYCLED rather than the one on disk — same live-preview
        # rule as `layout` and `lang`. Placed only after `inner` is known (see
        # `_with_demo`), so the demo fills existing space instead of setting the
        # box width from a sample table.
        demo = cursor_field.display_preview(cursor_value)
    if confirm_reset:
        if page is None:
            prompt = i18n.t("menu.reset_confirm", lang=lang, default=_RESET_CONFIRM_EN)
        else:
            prompt = i18n.t("menu.reset_page_confirm", lang=lang, default=_RESET_PAGE_CONFIRM_EN)
        notes.append((f"⚠ {prompt}", YELLOW))
    if confirm_reset_field is not None:
        pending = next((f for f in fields if f.key == confirm_reset_field), None)
        if pending is not None:
            prompt = i18n.t(
                "menu.reset_field_confirm",
                lang=lang,
                default=_RESET_FIELD_CONFIRM_EN,
                label=pending.display_label(lang),
                value=_field_default_display(pending, lang),
            )
            notes.append((f"⚠ {prompt}", YELLOW))
    if confirm_schedule:
        prompt = i18n.t("menu.schedule_confirm", lang=lang, default=_SCHEDULE_CONFIRM_EN)
        notes.append((f"⚠ {prompt}", YELLOW))
    if warning is not None:
        notes.append((f"⚠ {warning}", YELLOW))
    if error is not None:
        notes.append((f"⚠ {error}", RED))
    notes.append(("", ""))
    if page is None:
        notes.append((i18n.t("menu.keys", lang=lang, default=_FOOTER_HINT_EN), DIM))
    else:
        notes.append((i18n.t("menu.keys_page", lang=lang, default=_PAGE_HINT_EN), DIM))
    if not narrow:
        # ``inner`` is the visible width of everything between the two vertical
        # borders (both the top/bottom dash rule and every content row) — kept
        # to a single number so every returned line has identical visible width.
        # (Narrow fixed ``inner`` from its budget up front instead: there the
        # box does not grow to fit the content, the content wraps to fit the
        # box.)
        # Reserve for every help message, not just the selected field's, so
        # moving the cursor never resizes the box.
        max_line = max(
            *(visible_len(line) for line in field_rows),
            *(visible_len(text) for text, _ in notes),
            *(
                visible_len(field.display_help(lang, value=values.get(field.key, field.default)))
                for field in rows
            ),
            0,
        )
        inner = max(max_line + 3, visible_len(title) + 4, _MIN_WIDTH - 2)
        if width is not None:
            inner = max(inner, width - 2)
        # …but never wider than the screen. A box that overflows wraps every
        # row, so the in-place repaint's line count no longer matches the rows
        # actually used and the previous frame survives on screen — which is
        # what made switching to a shorter language leave the old English frame
        # behind. The longest help strings are ~200 columns; they wrap below.
        screen = _present.terminal_width()
        if screen is not None:
            inner = max(min(inner, screen - 2), _MIN_WIDTH - 2)
        text_width = inner - 3

    # Reserve the tallest help block any field can produce, so moving the
    # cursor onto a field whose help wraps one line further does not resize the
    # box (the pre-wrap renderer reserved this horizontally instead).
    reserve = 0
    if not narrow and rows:
        reserve = max(
            len(wrap(field.display_help(lang, value=values.get(field.key, field.default)), text_width))
            for field in rows
        )
    for position, (text, color) in enumerate(notes):
        if not text:
            body.append("")
            continue
        # Wrapped to the budget instead of setting the box width — the footer
        # hint alone is ~75 columns and would otherwise decide it.
        rendered = _wrapped(text, color, text_width)
        body.extend(rendered)
        if position == 0 and reserve:  # notes[0] is the help line when fields exist
            body.extend([""] * (reserve - len(rendered)))

    if demo:
        body = _with_demo(body, field_rows, demo, inner=inner, narrow=narrow)

    dashes = inner - visible_len(title) - 3
    # Corners off the value being EDITED, like `layout` and `lang` above, so
    # cycling the style row re-rounds this box on the spot instead of at the
    # next launch.
    top_left, top_right, bottom_left, bottom_right = _present.corners(
        values.get("table_style")  # type: ignore[arg-type]
    )
    top = f"{CYAN}{top_left}─ {BOLD}{title}{RESET}{CYAN} {'─' * dashes}{top_right}{RESET}"
    # ``elide`` is a no-op for every line that fits; it only bites when the
    # clamp above put the box narrower than an unwrapped row (a long label plus
    # value on a small screen), where an overflowing row would break the border.
    content_lines = []
    for line in body:
        cut = elide(line, inner - 2)
        if cut is not line:
            cut += RESET  # the truncated tail may have taken the row's own reset
        content_lines.append(
            f"{CYAN}│{RESET}  {cut}{' ' * (inner - 2 - visible_len(cut))}{CYAN}│{RESET}"
        )
    bottom = f"{CYAN}{bottom_left}{'─' * inner}{bottom_right}{RESET}"
    return [top, *content_lines, bottom]


# ── state machine (pure: no I/O, no terminal, fully testable) ────────────────


@dataclass(frozen=True)
class MenuState:
    """One frame of menu state. Frozen, so ``step`` returns a new value and a
    test can compare whole states instead of poking at attributes."""

    values: Mapping[str, object]
    #: Index into the VISIBLE rows (:func:`page_rows`), not into all the fields.
    cursor: int = 0
    #: Key of the row whose page is open; ``None`` on the main list.
    page: str | None = None
    editing: bool = False
    edit_buffer: str = ""
    error: str | None = None
    #: What the last save warned about; stays up until the next save.
    warning: str | None = None
    #: A change just landed in ``values`` and is waiting to be written. Set by
    #: every committing transition (autosave), cleared by :func:`_save`.
    pending_save: bool = False
    #: ``D`` was pressed and the reset-all is waiting for its ``y``. Nothing in
    #: ``values`` has changed yet, so any other key simply drops the prompt.
    confirm_reset: bool = False
    #: ``d`` was pressed on this field key and its single-field reset is
    #: waiting for its ``y``; ``None`` when no such prompt is open. Same
    #: nothing-has-changed-yet rule as ``confirm_reset`` — any other key just
    #: drops it.
    confirm_reset_field: str | None = None
    #: The page just opened is on but its OS job is missing; ``y`` registers it.
    #: Set by :func:`run_menu`, the only place that may ask the OS.
    confirm_schedule: bool = False
    quitting: bool = False
    #: Keys whose value the USER actually changed this session — the ONLY keys
    #: a save may write. ``values`` is a snapshot taken when the menu opened,
    #: so posting all of it to ``save_config`` would make the stale snapshot win
    #: over every concurrent write (another terminal's freshly-set token
    #: included) and would also materialise all six defaults into the file.
    #: ``frozenset`` — immutable, so it is a safe default on a frozen dataclass.
    touched: frozenset[str] = frozenset()


def _cycle_options(field: config_schema.Field) -> tuple[object, ...] | None:
    """The values this field cycles through, or ``None`` if it is typed.

    Read off the descriptor — an enum cycles its ``choices``, a bool cycles
    false/true. This is the single place "can this row be toggled?" is decided,
    so a new choices-bearing field is cyclable the moment it is declared.
    """
    if field.choices is not None:
        return field.choices
    if field.type is bool:
        return (False, True)
    return None


def _cycled(state: MenuState, field: config_schema.Field, delta: int) -> MenuState:
    options = _cycle_options(field)
    if options is None:
        return state
    current = state.values.get(field.key, field.default)
    position = options.index(current) if current in options else 0
    chosen = options[(position + delta) % len(options)]
    return replace(
        state,
        values={**state.values, field.key: chosen},
        touched=state.touched | {field.key},
        pending_save=True,
        error=None,
    )


def _reset_field(state: MenuState, field: config_schema.Field) -> MenuState:
    """Reset *field* to its default, through the same touched-keys autosave
    path as any other edit — called once the ``d``/``y`` confirmation in
    :func:`_step_confirm_reset_field` has landed. A no-op (no touch, no
    write) when the row is already at its default, same as committing an
    unchanged value in :func:`_step_editing` (also the reason ``d`` never
    needs to *ask* on an already-default row — see :func:`_step_browsing`)."""
    current = state.values.get(field.key, field.default)
    if current == field.default:
        return replace(state, error=None)
    return replace(
        state,
        values={**state.values, field.key: field.default},
        touched=state.touched | {field.key},
        pending_save=True,
        error=None,
    )


def _seed_buffer(state: MenuState, field: config_schema.Field) -> str:
    """The edit buffer a freshly-opened row starts with.

    Empty for a masked field — ``field.format`` would hand back the MASK, and
    accepting that unchanged would write the mask over the real secret. For
    every other field ``format`` is lossless (bools ``true``/``false``, ints,
    plain strings all round-trip through ``field.parse``), so prefilling is
    both safe and the friendlier default.
    """
    if field.masked:
        return ""
    return field.format(state.values.get(field.key, field.default))


def _step_editing(
    state: MenuState, event: kr.KeyEvent, field: config_schema.Field
) -> MenuState:
    if event.key is kr.Key.ESCAPE:
        return replace(state, editing=False, edit_buffer="", error=None)
    if event.key is kr.Key.BACKSPACE:
        return replace(state, edit_buffer=state.edit_buffer[:-1])
    if event.key is kr.Key.CHAR and event.char:
        if field.type is int:
            # Calculator-style keypad: digits only; a fresh digit replaces a
            # lone leading zero instead of stacking onto it ("0" + "6" is
            # "6", never a displayed "06"); the buffer is capped at as many
            # digits as the field's own maximum needs (100 -> 3) and is
            # clamped live the instant it would exceed that maximum — it
            # never shows a number the schema would reject on Enter.
            if event.char not in "0123456789":
                return state
            buffer = "" if state.edit_buffer == "0" else state.edit_buffer
            digit_cap = len(str(field.maximum)) if field.maximum is not None else None
            if digit_cap is not None and len(buffer) >= digit_cap:
                return state
            candidate = buffer + event.char
            if field.maximum is not None and int(candidate) > field.maximum:
                candidate = str(field.maximum)
            return replace(state, edit_buffer=candidate)
        if field.max_len is not None and len(state.edit_buffer) >= field.max_len:
            # Live-clamped like the digit cap above: a held key or a pasted
            # flood stops growing the buffer instead of ballooning it one
            # redraw at a time.
            return state
        return replace(state, edit_buffer=state.edit_buffer + event.char)
    if event.key is kr.Key.ENTER:
        if field.masked and not state.edit_buffer:
            # Empty commit on a secret = CANCEL, keep what is stored. Writing
            # "" here would silently destroy the token, which is the very bug
            # the empty seed exists to prevent. See module docstring.
            return replace(state, editing=False, edit_buffer="", error=None)
        raw = state.edit_buffer
        empty_value = _empty_buffer_value(field)
        if not raw and empty_value is not None:
            # Calculator-style: backspacing a clamped numeric field down to
            # nothing commits the floor, not an error — the same rule the row
            # and the help line display while editing.
            raw = field.format(empty_value)
        try:
            value = field.parse(raw)
        except ValueError as exc:
            # Stay in edit mode with the schema's own message: the invalid
            # value never enters `values`, so it can never reach disk.
            return replace(state, error=str(exc))
        if value == state.values.get(field.key, field.default):
            # Committing the value that is already there is not a change: don't
            # mark it touched (that would make an untouched key win over a
            # concurrent write) and don't trigger a pointless write.
            return replace(state, editing=False, edit_buffer="", error=None)
        return replace(
            state,
            values={**state.values, field.key: value},
            touched=state.touched | {field.key},
            editing=False,
            edit_buffer="",
            error=None,
            pending_save=True,
        )
    return state  # UNKNOWN, arrows, anything else: ignored, buffer intact


def _step_confirm_reset(
    state: MenuState, event: kr.KeyEvent, fields: Sequence[config_schema.Field]
) -> MenuState:
    """Answer the ``D`` prompt: ``y`` resets, ANYTHING else cancels.

    Cancel-by-default is deliberate — a reset blanks a stored token, so a
    keypress the user did not mean as "yes" must never be read as one.
    """
    if not (event.key is kr.Key.CHAR and event.char in ("y", "Y")):
        return replace(state, confirm_reset=False, error=None)
    defaults = {field.key: field.default for field in fields}
    return replace(
        state,
        values={**state.values, **defaults},
        # Touch every field so the write actually restores them; a key this
        # ai-accounts does not declare is left in the file untouched.
        touched=state.touched | frozenset(defaults),
        confirm_reset=False,
        pending_save=bool(defaults),
        error=None,
    )


def _step_confirm_reset_field(
    state: MenuState, event: kr.KeyEvent, fields: Sequence[config_schema.Field]
) -> MenuState:
    """Answer the ``d`` prompt for the single field named by
    ``state.confirm_reset_field``: ``y`` resets just that field, ANYTHING
    else cancels back to browsing with no change — same cancel-by-default
    rule as :func:`_step_confirm_reset`."""
    if not (event.key is kr.Key.CHAR and event.char in ("y", "Y")):
        return replace(state, confirm_reset_field=None, error=None)
    field = next((f for f in fields if f.key == state.confirm_reset_field), None)
    if field is None:
        return replace(state, confirm_reset_field=None, error=None)
    return replace(_reset_field(state, field), confirm_reset_field=None)


def _step_confirm_schedule(state: MenuState, event: kr.KeyEvent) -> MenuState:
    """Answer the "not scheduled yet" prompt: ``y`` saves the page's switch
    again, which registers its job; ANYTHING else just drops the prompt."""
    state = replace(state, confirm_schedule=False)
    if state.page is None or not (event.key is kr.Key.CHAR and event.char in ("y", "Y")):
        return state
    return replace(state, touched=state.touched | {state.page}, pending_save=True)


def _step_browsing(
    state: MenuState, event: kr.KeyEvent, all_fields: Sequence[config_schema.Field]
) -> MenuState:
    fields = page_rows(all_fields, state.page)
    if state.page is not None and (
        event.key is kr.Key.ESCAPE or (event.key is kr.Key.CHAR and event.char == "q")
    ):
        opener = [f.key for f in page_rows(all_fields)].index(state.page)
        return replace(state, page=None, cursor=opener, error=None)
    if event.key is kr.Key.CHAR and event.char == "D":
        return replace(state, confirm_reset=True, error=None)
    if not fields:
        # No rows to move over, cycle or edit — only quit stays meaningful.
        if event.key is kr.Key.CHAR and event.char == "q":
            return replace(state, quitting=True)
        return state
    field = fields[state.cursor]
    if event.key is kr.Key.CHAR and event.char == "d":
        if state.values.get(field.key, field.default) == field.default:
            return replace(state, error=None)  # already at default: nothing to confirm
        return replace(state, confirm_reset_field=field.key, error=None)
    if event.key is kr.Key.UP:
        return replace(state, cursor=(state.cursor - 1) % len(fields), error=None)
    if event.key is kr.Key.DOWN:
        return replace(state, cursor=(state.cursor + 1) % len(fields), error=None)
    if event.key is kr.Key.RIGHT or (event.key is kr.Key.CHAR and event.char == " "):
        return _cycled(state, field, 1)
    if event.key is kr.Key.LEFT:
        return _cycled(state, field, -1)
    if event.key is kr.Key.ENTER:
        if state.page is None and any(f.page == field.key for f in all_fields):
            return replace(state, page=field.key, cursor=0, error=None)
        if _cycle_options(field) is not None:
            return _cycled(state, field, 1)
        return replace(
            state, editing=True, edit_buffer=_seed_buffer(state, field), error=None
        )
    if event.key is kr.Key.CHAR and event.char == "q":
        return replace(state, quitting=True)
    return state


def step(
    state: MenuState,
    event: kr.KeyEvent,
    fields: Sequence[config_schema.Field] = config_schema.FIELDS,
) -> MenuState:
    """*state* advanced by one keypress. Pure — the only function tests need.

    ``Key.UNKNOWN`` (T2 leaves SS3 arrows and Home/End/PgUp/PgDn undecoded)
    returns *state* unchanged rather than raising.
    """
    if event.key is kr.Key.CTRL_C:
        return replace(
            state,
            quitting=True,
            editing=False,
            confirm_reset=False,
            confirm_reset_field=None,
            confirm_schedule=False,
        )
    if state.confirm_schedule:
        return _step_confirm_schedule(state, event)
    if state.confirm_reset:
        # The main list resets everything, what its pages hold included.
        return _step_confirm_reset(state, event, fields if state.page is None else page_rows(fields, state.page))
    if state.confirm_reset_field is not None:
        return _step_confirm_reset_field(state, event, fields)
    if state.editing:
        return _step_editing(state, event, page_rows(fields, state.page)[state.cursor])
    return _step_browsing(state, event, fields)


# ── terminal shell (thin: draw, read one key, hand it to `step`) ─────────────


def run_menu(
    title: str,
    fields: Sequence[config_schema.Field] = config_schema.FIELDS,
    values: Mapping[str, object] | None = None,
    *,
    read: Callable[[], kr.KeyEvent] = kr.read_key,
    out=None,
    saver: _Saver | None = None,
) -> int:
    """Run the interactive menu until the user quits. Returns an exit code.

    *read* is the injection seam: production passes ``_keyreader.read_key``,
    tests pass an iterator of ``KeyEvent``s and never touch a terminal.
    *saver* is the same seam for the write side; the default autosaves in the
    background and is flushed before this function returns.
    """
    out = sys.stdout if out is None else out
    saver = _Saver() if saver is None else saver
    state = MenuState(values=dict(autoswitch.load_config() if values is None else values))
    painted = 0
    with kr.raw_mode():
        try:
            while True:
                painted = _present.repaint(
                    render(
                        title,
                        fields,
                        state.values,
                        state.cursor,
                        page=state.page,
                        editing=state.editing,
                        edit_buffer=state.edit_buffer,
                        error=state.error,
                        warning=state.warning,
                        confirm_reset=state.confirm_reset,
                        confirm_reset_field=state.confirm_reset_field,
                        confirm_schedule=state.confirm_schedule,
                    ),
                    out,
                    painted,
                )
                left = state.page
                state = step(state, read(), fields)
                if state.page is not None and left is None:
                    opener = page_rows(fields, state.page)[0]
                    state = replace(state, confirm_schedule=_unscheduled(opener, state.values))
                if state.pending_save:
                    state = _save(state, saver)
                if state.quitting:
                    # Don't consume a failure there is no frame left to draw:
                    # `close` below reports whatever the last write hit.
                    break
                # A background write that failed reports itself on the next
                # frame — the keypress that queued it did not wait for it.
                failure = saver.take_error()
                if failure is not None:
                    state = replace(state, error=failure)
                warning = saver.take_warning()
                if warning is not None:
                    state = replace(state, warning=warning)
        except KeyboardInterrupt:
            # cbreak leaves ISIG on, so a real Ctrl-C arrives as a signal
            # rather than as a decodable byte — same exit as pressing `q`.
            state = replace(state, quitting=True)
        finally:
            out.write("\n")  # step off the frame's last line (see _present.repaint)
    failure = saver.close()
    if warning := saver.take_warning():
        log_yellow(f"⚠️  {warning}")
    if failure is not None:
        # The last write did not land and there is no frame left to show it on.
        log_red(f"❌ {failure}")
    return 0


def _save(state: MenuState, saver: _Saver) -> MenuState:
    # ONLY the keys the user actually touched. Handing over the whole snapshot
    # would defeat `save_config`'s merge (every on-disk value would lose to a
    # value read before the session started) and silently revert another
    # terminal's write, secrets included.
    updates = {key: state.values[key] for key in state.touched if key in state.values}
    saver.submit(updates)
    return replace(state, pending_save=False, touched=frozenset(), warning=None)


# ── non-TTY numbered fallback ───────────────────────────────────────────────


def _ask(prompt: str, *, secret: bool = False) -> str | None:
    """``input()`` that answers ``None`` instead of exploding on EOF/Ctrl-C.

    In narrow mode a long prompt is wrapped to the budget here rather than at
    each call site: all three prompts (pick a setting, type a new value,
    install auto-switch) are full sentences well over 40 columns, and they all
    route through this one function. Everything but the last wrapped line is
    printed, so the cursor still sits directly after the prompt text.
    """
    if _present.layout_mode() == "narrow":
        # ``wrap`` rstrips each part, which would eat the space a prompt ends
        # on and jam the cursor against the colon — so it is split off, the
        # text wrapped inside the remaining budget, and the space put back.
        tail = prompt[len(prompt.rstrip()) :]
        *leading, prompt = wrap(prompt.rstrip(), _present.narrow_width() - visible_len(tail))
        for line in leading:
            print(line)
        prompt += tail
    try:
        if secret:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                return getpass.getpass(prompt).strip()
        return input(prompt).strip()
    except getpass.GetPassWarning:
        log_red("Secret input requires a terminal with echo disabled; value was not changed.")
        return None
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def fallback_menu(title: str, fields: Sequence[config_schema.Field] = config_schema.FIELDS) -> int:
    """Numbered picker for when a keyboard menu is impossible (piped stdin,
    CI, `| cat`). Prints the whole config first, so an immediate EOF has
    already been answered — see the module docstring for the exit-0 contract.

    In narrow mode the listing stacks and wraps to the same budget
    :func:`render` uses, so a `` N) label: value`` line cannot run off a
    phone-width screen. The number keeps its own column either way — it is
    what the user has to type back."""
    cfg = autoswitch.load_config()
    narrow = _present.layout_mode() == "narrow"
    budget = _present.narrow_width() if narrow else 0
    print(f"{BOLD}{title}{RESET}")
    for index, field in enumerate(fields, start=1):
        label = ("↳ " if field.page else "") + field.display_label()
        if not narrow:
            print(f"  {index}) {label}: {_format_value(field, cfg.get(field.key, field.default))}")
            continue
        # One shared number column, so every value lines up at the same indent
        # instead of shifting right when the list reaches 10 entries.
        prefix = f"  {index:>{len(str(len(fields)))}}) "
        indent = visible_len(prefix)
        for part_index, part in enumerate(wrap(label, budget - indent)):
            print(f"{prefix if not part_index else ' ' * indent}{part}")
        text, color = _value_parts(field, cfg.get(field.key, field.default))
        for part in wrap(text, budget - indent - 2):
            print(f"{' ' * (indent + 2)}{color}{part}{RESET}")

    selection = _ask(i18n.t("menu.select", default="Select a setting to change (blank to exit): "))
    if selection is None or not selection:
        return 0
    if not selection.isdecimal() or not 1 <= int(selection) <= len(fields):
        log_red(f'❌ {i18n.t("menu.bad_number", default="Enter one of the setting numbers shown above.")}')
        return 1
    field = fields[int(selection) - 1]
    print(f"{DIM}   {field.display_help()}{RESET}")

    # A bool has no `choices`, but the listing above now shows it as On/Off —
    # this is the one path where a bool is typed, so name what `parse` takes.
    choices = field.choices or (("true", "false") if field.type is bool else None)
    hint = f" ({'/'.join(choices)})" if choices else ""
    if field.masked:
        hint = " " + i18n.t("menu.masked_hint", default="(blank keeps the current value)")
    raw = _ask(
        i18n.t(
            "menu.prompt",
            default="New value for {label}{hint}: ",
            label=field.display_label(),
            hint=hint,
        ),
        secret=field.masked,
    )
    if raw is None:
        return 0
    if field.masked and not raw:
        # Same rule as the keyboard menu: an empty commit on a secret cancels
        # rather than blanking it. See module docstring.
        return 0
    try:
        value = field.parse(raw)
    except ValueError as exc:
        log_red(f"❌ {exc}")
        return 1
    try:
        _save_config({field.key: value})
    except ValueError as exc:
        # A pre-existing invalid value elsewhere in the stored config (e.g. a
        # hand-edited "notify") poisons the whole-dict rewrite even when the
        # user only touched an unrelated field.
        log_red(f"❌ {exc}")
        return 1
    print(f"{field.key} = {field.format(value) if field.masked else value}")
    return 0


# ── cmd_config: the one entry point all six CLIs delegate to ───────────────


def _valid_keys() -> dict[str, object]:
    """The authoritative key list. ``autoswitch.DEFAULTS`` (not
    ``config_schema.FIELDS``) so a key a newer ai-accounts added to DEFAULTS is
    still settable — matching the legacy block's behaviour exactly."""
    return autoswitch.DEFAULTS


def _descriptor(key: str) -> config_schema.Field:
    """*key*'s schema descriptor, synthesised from its default when the key is
    known to ``DEFAULTS`` but not declared in ``FIELDS`` — so parsing is always
    the schema's, never a second hand-kept type table.

    Caveat for a future *secret*: a synthesised descriptor is ``masked=False``
    (a default value carries no mask flag), so a new secret key MUST be
    declared in ``config_schema.FIELDS`` with ``masked=True``, not dropped into
    ``autoswitch.DEFAULTS`` alone, or its ``set`` echo would print in the
    clear. Every path that displays a *stored* value already reads the flag
    from the schema, so declaring it there is the whole fix."""
    declared = config_schema.field(key)
    if declared is not None:
        return declared
    default = _valid_keys()[key]
    return config_schema.Field(
        key=key, type=type(default), default=default, label=key, help=""
    )


def _unknown_key(key: str) -> int:
    log_red(
        f"❌ Unknown config key: {key!r}. Valid keys: "
        + ", ".join(sorted(_valid_keys()))
    )
    return 1


def cmd_config_get(key: str | None, *, hidden: frozenset[str] = frozenset()) -> int:
    cfg = autoswitch.masked_config()
    if key is None:
        for name, value in cfg.items():
            if name not in hidden:
                print(f"{name} = {value}")
        return 0
    if key not in cfg:
        return _unknown_key(key)
    print(f"{key} = {cfg[key]}")
    return 0


def cmd_config_set(key: str, raw_value: str) -> int:
    if key not in _valid_keys():
        return _unknown_key(key)
    field = _descriptor(key)
    try:
        value = field.parse(raw_value)
    except ValueError as exc:
        log_red(f"❌ {exc}")
        return 1
    try:
        _save_config({key: value})
    except ValueError as exc:
        # A pre-existing invalid value elsewhere in the stored config (e.g. a
        # hand-edited "notify") poisons the merged rewrite even when the user
        # only set an unrelated key — same treatment as `_save` and
        # `fallback_menu`, the other two callers.
        log_red(f"❌ {exc}")
        return 1
    # Masked keys echo masked (see module docstring); everything else echoes
    # the stored value byte-identically to the legacy block.
    print(f"{key} = {field.format(value) if field.masked else value}")
    return 0


# ── config export / import: settings between machines, secrets left behind ──


def _portable_fields() -> tuple[config_schema.Field, ...]:
    """Every declared field an export may carry — i.e. every non-secret one.

    Read off ``masked``, never a hand-kept key list: a secret added to
    ``config_schema.FIELDS`` must not start leaking into export files just
    because this module was never updated (same rule as
    ``autoswitch.masked_config``). Deliberately NOT filtered by *prog*: an
    export is a backup, and dropping the Antigravity keys just because it ran
    from ``codex-accounts config export`` would silently lose settings the
    importing machine still has.
    """
    return tuple(f for f in config_schema.FIELDS if not f.masked)


def _secret_keys() -> tuple[str, ...]:
    return tuple(f.key for f in config_schema.FIELDS if f.masked)


def cmd_config_export(path: str | None) -> int:
    """Write the non-secret settings as JSON to *path* (stdout when ``None``).

    Written owner-only through the same helper as the config file itself: the
    payload holds no secret, but a settings backup is still nobody else's
    business. Stdout keeps the JSON on stdout and the notice on stderr, so
    ``config export | …`` pipes cleanly.
    """
    cfg = autoswitch.load_config()
    payload = {f.key: cfg.get(f.key, f.default) for f in _portable_fields()}
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if path is None:
        print(text, end="")
        target = i18n.t("menu.export_stdout", default="standard output")
    else:
        try:
            autoswitch._write_private(Path(path), text)
        except (OSError, ValueError) as exc:
            # ValueError, not just OSError: an embedded null byte in the path
            # raises it from pathlib rather than the OS, and a crash traceback
            # is a worse answer than "❌ that path is unusable".
            log_red(f"❌ {exc}")
            return 1
        target = path
    log_green(
        "✅ "
        + i18n.t(
            "menu.export_done",
            default="Exported {count} settings to {target}",
            count=len(payload),
            target=target,
        )
    )
    log_yellow(
        "⚠️  "
        + i18n.t(
            "menu.export_secrets",
            default="Secrets are never exported — set these again on the other machine: {keys}",
            keys=", ".join(_secret_keys()),
        )
    )
    return 0


def cmd_config_import(path: str) -> int:
    """Apply the settings in the JSON file at *path*, all or nothing.

    Three things are deliberately never written, and each is reported rather
    than dropped in silence:

    * **Secrets.** A masked key in the file is skipped, not applied — an
      exported file has none, so a value here is either hand-written or a
      mask (``********WXYZ``) someone pasted, and writing either destroys the
      real token already stored on this machine.
    * **Unknown keys.** A key from a newer ai-accounts is left alone instead
      of being written back as an unvalidated blob.
    * **Anything invalid.** One bad value aborts the whole import before the
      first write, so a half-applied config can never be the outcome.
    """
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log_red(f"❌ {exc}")
        return 1
    if not isinstance(raw, dict):
        log_red(
            "❌ "
            + i18n.t(
                "menu.import_not_object",
                default="{path} is not a JSON object of settings",
                path=path,
            )
        )
        return 1

    secrets = _secret_keys()
    updates: dict[str, object] = {}
    skipped: list[str] = []
    for key, value in raw.items():
        if key in secrets or key not in _valid_keys():
            skipped.append(key)
            continue
        field = _descriptor(key)
        try:
            # Values arrive JSON-typed (bool/int/str); route them through the
            # schema anyway so a range, choice or type mistake is caught here
            # rather than stored — `parse` speaks strings, and `format` is the
            # round-trippable form for every non-masked field.
            updates[key] = field.parse(field.format(value))
        except ValueError as exc:
            log_red(f"❌ {exc}")
            return 1
    try:
        _save_config(updates)
    except ValueError as exc:
        log_red(f"❌ {exc}")
        return 1
    log_green(
        "✅ "
        + i18n.t(
            "menu.import_done",
            default="Imported {count} settings from {path}",
            count=len(updates),
            path=path,
        )
    )
    if skipped:
        log_yellow(
            "⚠️  "
            + i18n.t(
                "menu.import_skipped",
                default="Skipped (secrets are never imported, unknown keys are left alone): {keys}",
                keys=", ".join(skipped),
            )
        )
    return 0


def cmd_config(rest: list[str], *, prog: str = "ai-accounts") -> int:
    """``<prog> config [...]`` — the shared implementation for all six CLIs.

    No args → interactive menu, or the numbered fallback when a keyboard menu
    is impossible. ``get [key]`` / ``set <key> <value>`` keep the legacy
    scriptable behaviour. *prog* labels output and selects visible fields.
    """
    hidden = frozenset(
        f.key for f in config_schema.FIELDS
        if f.programs is not None and prog not in f.programs
    )
    fields = tuple(f for f in config_schema.FIELDS if f.key not in hidden)
    if not rest:
        title = f"{prog} config (v{package_version()})"
        if kr.is_interactive_tty():
            # Offer the timer for a timer-dependent key switched ON this session, or one on
            # that is an explicit opt-in (default off). Default-on keys already being on
            # would nag on every exit.
            timer_fields = [f for f in fields if f.needs_timer]
            cfg = autoswitch.load_config()
            was_on = {f.key: autoswitch.config_flag(f.key, cfg) for f in timer_fields}
            result = run_menu(title, fields)
            cfg = autoswitch.load_config() if result == 0 else {}
            if result == 0 and any(
                autoswitch.config_flag(f.key, cfg) and (not was_on[f.key] or not f.default)
                for f in timer_fields
            ):
                from . import autoswitch_setup

                answer = (
                    _ask(
                        i18n.t(
                            "menu.install_prompt",
                            default=(
                                "Auto-switch setup (scheduled timer + hooks) is not fully"
                                " installed. Install it now? [y/N]: "
                            ),
                        )
                    )
                    if not autoswitch_setup.is_installed()
                    else None
                )
                if answer is not None and answer.lower() in {"y", "yes"}:
                    autoswitch_setup.install()
            return result
        return fallback_menu(title, fields)
    if rest[0] == "get":
        return cmd_config_get(rest[1] if len(rest) > 1 else None, hidden=hidden)
    if rest[0] == "set" and len(rest) == 3:
        return cmd_config_set(rest[1], rest[2])
    if rest[0] == "export" and len(rest) <= 2:
        return cmd_config_export(rest[1] if len(rest) > 1 else None)
    if rest[0] == "import" and len(rest) == 2:
        return cmd_config_import(rest[1])
    log_red(
        "❌ "
        + i18n.t(
            "menu.usage",
            default=(
                "Usage: {prog} config get [key] | config set <key> <value>"
                " | config export [file] | config import <file>"
            ),
            prog=prog,
        )
    )
    return 1
