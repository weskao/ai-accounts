"""The last good quota reading of each saved account, for `list` rows whose live query failed.

Usage endpoints rate-limit: Anthropic answers 429 to most queries for an account that is
in use, which used to blank exactly the active row. Percentages, reset times and the
account's id or email only, never credentials.
"""

from __future__ import annotations

import dataclasses
import time
import typing
from collections.abc import Hashable, Sequence
from pathlib import Path
from typing import Any, TypeVar

from . import autoswitch
from ._utils import atomic_write_json
from .usage_format import UsageWindow

Snapshot = TypeVar("Snapshot")

# Only failures that say nothing about the account; a rejected login must stay visible.
_TRANSIENT = ("HTTP 429", "HTTP 5", "network error")


def _rebuild(kind: type, data: dict[str, Any]) -> Any:
    """Inverse of `dataclasses.asdict` for a usage snapshot and the dataclasses nested in it."""
    hints = typing.get_type_hints(kind)
    values = {}
    for name, value in data.items():
        if isinstance(value, dict):
            options = (hints[name], *typing.get_args(hints[name]))
            value = _rebuild(next(option for option in options if dataclasses.is_dataclass(option)), value)
        values[name] = tuple(value) if isinstance(value, list) else value
    return kind(**values)


def _last_reading(entry: object, identity: object, usage: Any, now: float) -> Any:
    """*entry* as a snapshot carrying *usage*'s error, or *usage* itself when it cannot stand in."""
    if not isinstance(entry, dict) or entry.get("identity") != identity:
        return usage
    try:
        reading = _rebuild(type(usage), entry["snapshot"])
    except (AttributeError, KeyError, StopIteration, TypeError):
        return usage
    windows = {
        field.name: window
        for field in dataclasses.fields(reading)
        if isinstance(window := getattr(reading, field.name), UsageWindow)
    }
    # A window that has reset since says nothing about the current one.
    ended = {
        name: None
        for name, window in windows.items()
        if (window.reset_time or reading.refreshed_at + (window.window_minutes or 0) * 60) <= now
    }
    if len(ended) == len(windows):
        return usage
    return dataclasses.replace(reading, **ended, plan=usage.plan or reading.plan, error=usage.error)


def with_last_readings(
    tool: str, rows: Sequence[tuple[Path, Hashable | None, Snapshot]]
) -> list[Snapshot]:
    """The snapshot to show for each `(profile, account id or email, live snapshot)` row.

    Good readings are remembered. A row that failed for a passing reason gets the same
    account's last one, still carrying the error so UPDATED can say why it is old.
    One entry per saved profile; entries of deleted profiles go at the next write.
    """
    # shortcut: two runs at once can lose one's readings, lock the file if that ever matters.
    path = autoswitch.config_path().parent / tool / "last-readings.json"
    cache = autoswitch._read_json(path)
    now = time.time()
    shown, fresh = [], {}
    for profile, key, usage in rows:
        identity = list(key) if isinstance(key, tuple) else key  # as JSON gives it back
        if identity and usage.error is None and usage.refreshed_at is not None:
            fresh[profile.stem] = {"identity": identity, "snapshot": dataclasses.asdict(usage)}
        elif identity and usage.refreshed_at is None and (usage.error or "").startswith(_TRANSIENT):
            usage = _last_reading(cache.get(profile.stem), identity, usage, now)
        shown.append(usage)
    if fresh:
        folder = rows[0][0].parent
        kept = {name: entry for name, entry in cache.items() if (folder / f"{name}.json").is_file()}
        try:
            atomic_write_json(path, {**kept, **fresh})
        except OSError:
            pass  # the list itself matters more than remembering it
    return shown
