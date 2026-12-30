"""Install lifecycle hooks that dispatch to the shared autoswitch engine."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeAlias, cast

from . import _utils as u
from ._utils import log_yellow

MANAGED_HOOK = "ai-accounts-autoswitch"
JsonValue: TypeAlias = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject: TypeAlias = dict[str, JsonValue]
JsonList: TypeAlias = list[JsonValue]
_MODULES = {
    "codex": "ai_accounts.codex_accounts",
    "claude": "ai_accounts.claude_accounts",
    "agy": "ai_accounts.gemini_accounts",
}
_GROUPED_EVENTS = {
    "codex": ("Stop", "PostModelRequest"),
    "claude": ("Stop", "StopFailure"),
}


def command(provider: str) -> str:
    """The stable, shell-safe command installed in a provider's lifecycle hook."""
    args = [sys.executable, "-m", "ai_accounts.autoswitch_hooks", "run", provider]
    if u.IS_WINDOWS:
        return subprocess.list2cmdline(args)
    # Claude's settings.json is often a dotfile synced across machines: write an
    # interpreter under the home dir as "$HOME/..." (Claude runs hooks via a shell).
    # shortcut: Codex/agy keep the literal path; extend if their configs get synced.
    home = str(Path.home())
    rest = sys.executable[len(home) :]
    if provider == "claude" and rest.startswith("/") and sys.executable.startswith(home) \
            and not any(c in rest for c in '"$`\\'):
        return f'"$HOME{rest}" ' + shlex.join(args[1:])
    return shlex.join(args)


def module(provider: str) -> str:
    """Existing provider CLI module for a quota-aware hook provider."""
    return _MODULES[provider]


def _paths() -> dict[str, Path]:
    return {
        "codex": Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "hooks.json",
        "claude": Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
        / "settings.json",
        "agy": Path(os.environ.get("GEMINI_HOME", Path.home() / ".gemini"))
        / "config"
        / "hooks.json",
    }


def providers() -> tuple[str, ...]:
    """Quota-aware CLIs that can receive a Stop hook on this platform.

    `agy` switching needs the OS credential store the live session sits in, so
    it drops out wherever that is unreachable (a Linux box with no libsecret).
    """
    reachable, _reason = u.go_keyring_available()
    return ("codex", "claude", "agy") if reachable else ("codex", "claude")


def _load(path: Path) -> JsonObject:
    if not path.exists():
        return {}
    try:
        data = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot merge autoswitch hook into {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"cannot merge autoswitch hook into {path}: expected a JSON object")
    return cast(JsonObject, data)


def _save(path: Path, data: JsonObject) -> None:
    from . import autoswitch

    autoswitch._write_private(path, json.dumps(data, indent=2) + "\n")  # pyright: ignore[reportPrivateUsage]  # canonical atomic 0600 writer


def _is_managed(hook: JsonValue, provider: str) -> bool:
    """Whether a hook entry is ai-accounts's own, whatever interpreter installed it.

    The installed command embeds `sys.executable`, so the same hook reads
    differently from an editable checkout and from a `uv tool` install. Owning
    a hook by its module marker keeps a reinstall a rewrite instead of a
    duplicate (grouped hooks) or a false ownership clash (`agy`).
    """
    if not isinstance(hook, dict):
        return False
    return f"-m ai_accounts.autoswitch_hooks run {provider}" in str(hook.get("command", ""))


def _managed_commands(groups: JsonList, provider: str) -> list[str]:
    return [
        str(cast(JsonObject, hook).get("command", ""))
        for group in groups
        for hook in (_handlers(group) or [])
        if _is_managed(hook, provider)
    ]


def _handlers(group: JsonValue) -> JsonList | None:
    if not isinstance(group, dict):
        return None
    value = group.get("hooks")
    return value if isinstance(value, list) else None


def _grouped_update(provider: str, *, remove: bool = False) -> Callable[[JsonObject], bool]:
    def update(data: JsonObject) -> bool:
        hooks = data.get("hooks")
        if hooks is None and not remove:
            hooks = data["hooks"] = {}
        if not isinstance(hooks, dict):
            if remove:
                return False
            raise ValueError("hooks must be a JSON object")
        changed = False
        for event in _GROUPED_EVENTS[provider]:
            groups = hooks.get(event)
            if remove:
                if isinstance(groups, list):
                    changed |= _prune_managed(groups, provider)
                continue
            if groups is None:
                groups = hooks[event] = []
            elif not isinstance(groups, list):
                raise ValueError(f"hooks.{event} must be a JSON array")
            value = command(provider)
            if event == "PostModelRequest":
                value += " failed"
            if _managed_commands(groups, provider) == [value]:
                continue
            _prune_managed(groups, provider)
            group: JsonObject = {"hooks": [{"type": "command", "command": value, "timeout": 30}]}
            if event == "StopFailure":
                group["matcher"] = "rate_limit|billing_error"
            groups.append(group)
            changed = True
        return changed

    return update


def _prune_managed(groups: JsonList, provider: str) -> bool:
    """Drop every ai-accounts-owned hook from `groups` in place."""
    kept: JsonList = []
    changed = False
    for group in groups:
        handlers = _handlers(group)
        if handlers is None:
            kept.append(group)
            continue
        remaining = [hook for hook in handlers if not _is_managed(hook, provider)]
        changed |= len(remaining) != len(handlers)
        if remaining:
            assert isinstance(group, dict)
            kept.append({**group, "hooks": remaining})
    if changed:
        groups[:] = kept
    return changed


def _agy_value() -> JsonObject:
    return {"Stop": [{"type": "command", "command": command("agy"), "timeout": 30}]}


def _owns_agy(entry: JsonValue) -> bool:
    if not isinstance(entry, dict):
        return False
    installed = [hook for value in entry.values() if isinstance(value, list) for hook in value]
    return bool(installed) and all(_is_managed(hook, "agy") for hook in installed)


def _install_agy_stop(data: JsonObject) -> bool:
    value = _agy_value()
    current = data.get(MANAGED_HOOK)
    if current == value:
        return False
    if current is not None and not _owns_agy(current):
        raise ValueError(f"{MANAGED_HOOK!r} is reserved for ai-accounts")
    data[MANAGED_HOOK] = value
    return True


def _remove_agy_stop(data: JsonObject) -> bool:
    if MANAGED_HOOK not in data:
        return False
    del data[MANAGED_HOOK]
    return True


def _grouped_installed(data: JsonObject, provider: str) -> Iterator[bool]:
    """Check ownership by module marker: python and python3 may be symlinks."""
    hooks = data.get("hooks")
    for event in _GROUPED_EVENTS[provider]:
        groups = hooks.get(event) if isinstance(hooks, dict) else None
        yield isinstance(groups, list) and bool(_managed_commands(groups, provider))


def is_installed() -> bool:
    """Whether every hook relevant to this OS is present, without writing."""
    paths = _paths()
    try:
        for provider in providers():
            data = _load(paths[provider])
            if provider == "agy":
                # Same ownership check as the grouped branch, for the same
                # interpreter-path-instability reason (see _grouped_installed).
                if not _owns_agy(data.get(MANAGED_HOOK)):
                    return False
            elif not all(_grouped_installed(data, provider)):
                return False
    except (OSError, ValueError):
        return False
    return True


def any_installed() -> bool:
    """Whether at least one ai-accounts hook is present (read-only).

    Post-upgrade repair re-installs hooks only when some exist: a user who
    never ran setup is not enrolled behind their back.
    """
    paths = _paths()
    for provider in ("codex", "claude", "agy"):
        try:
            data = _load(paths[provider])
        except (OSError, ValueError):
            continue
        if provider == "agy" and _owns_agy(data.get(MANAGED_HOOK)):
            return True
        if provider != "agy" and any(_grouped_installed(data, provider)):
            return True
    return False


def _change(path: Path, update: Callable[[JsonObject], bool]) -> None:
    try:
        data = _load(path)
        if update(data):
            _save(path, data)
    except (OSError, ValueError) as exc:
        # A hook must never make a successful config edit look failed or block
        # a provider's agent loop; the low-frequency timer remains the fallback.
        log_yellow(f"⚠️  Could not update autoswitch hook: {exc}")


def install() -> None:
    """Merge lifecycle hooks into each CLI with a usable quota API."""
    paths = _paths()
    for provider in providers():
        update = _install_agy_stop if provider == "agy" else _grouped_update(provider)
        _change(paths[provider], update)


def uninstall() -> None:
    """Remove only hooks owned by ai-accounts, leaving every user hook intact."""
    paths = _paths()
    for provider in providers():
        update = _remove_agy_stop if provider == "agy" else _grouped_update(provider, remove=True)
        _change(paths[provider], update)


def main(argv: list[str] | None = None) -> int:
    """Hook command: run one existing provider check and emit hook JSON."""
    args = sys.argv[1:] if argv is None else argv
    # Quota failures can end a turn without Stop. Never probe on successful
    # model requests: there can be many of them in one turn.
    if args == ["run", "codex", "failed"]:
        try:
            event = json.load(sys.stdin)
        except (OSError, ValueError):
            event = None
        if not isinstance(event, dict) or event.get("status") != "failed":
            print("{}")
            return 0
        args = args[:2]
    if len(args) != 2 or args[0] != "run" or args[1] not in _MODULES:
        return 2
    from . import migrations

    u.extend_background_path()
    os.environ[migrations.BACKGROUND_ENV] = "1"  # the child migrates data only, never repairs
    try:
        cmd = [sys.executable, "-m", _MODULES[args[1]], "autoswitch"]
        streams = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if args[1] == "codex":
            # Let the Stop hook return so the daemon can drain before restarting.
            if u.IS_WINDOWS:
                _ = subprocess.Popen(
                    cmd, **streams,
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                )
            else:
                _ = subprocess.Popen(cmd, **streams, start_new_session=True)
        else:
            _ = subprocess.run(cmd, **streams, check=False)
    except OSError:
        pass
    # All three CLI hook protocols require a JSON object; never disrupt an
    # agent turn if an optional quota probe or account switch fails.
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
