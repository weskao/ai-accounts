"""One-time installation shared by ``autoswitch setup`` and config."""

from __future__ import annotations


def install() -> None:
    """Install event hooks plus the low-frequency OS fallback, and the update
    jobs whose settings are on (as both are by default)."""
    from . import auto_update, autoswitch_hooks, autoswitch_timer, cli_update

    autoswitch_timer.install()
    autoswitch_hooks.install()
    cli_update.sync()
    auto_update.sync()


def is_installed() -> bool:
    """A complete setup needs both the scheduler and relevant hooks."""
    from . import autoswitch_hooks, autoswitch_timer

    return autoswitch_timer.status() == "installed" and autoswitch_hooks.is_installed()
