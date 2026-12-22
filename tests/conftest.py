"""Shared pytest fixtures for the whole suite.

**Locale pin (module level, HARD requirement, must run before any
``ai_accounts`` import).** Several module-level constants across the package
resolve the OS locale exactly ONCE, at first import, and freeze the result
for the rest of the process — by design (see ``config_schema.py``'s
``language`` field: "resolved once, at import"), but with a real
hermeticity cost for tests: ``config_schema.FIELDS``'s ``language`` entry,
``autoswitch.DEFAULTS`` (built from it), and every function whose default
argument is one of those two objects (e.g. ``config_menu.step``'s
``fields=config_schema.FIELDS`` parameter) all bake in whatever
``i18n.system_language()`` resolves to AT IMPORT TIME. A later per-test
fixture patching ``os.environ`` or even ``config_schema.FIELDS`` itself
cannot reach an already-bound function-default-argument object — the only
sound fix is to make the input deterministic BEFORE any of those first
imports happen. pytest always imports ``conftest.py`` before any test
module, so pinning the locale env vars here, at module scope (not inside a
fixture), guarantees every one of those baked-in values is ``"en"``
regardless of the locale the test process actually started under (a
contributor's or CI runner's non-English ``LANG``/``LC_ALL``/``LC_MESSAGES``).
"""

from __future__ import annotations

import os

os.environ["LANG"] = "en_US.UTF-8"
os.environ.pop("LC_ALL", None)
os.environ.pop("LC_MESSAGES", None)

import pytest

from ai_accounts import (
    _present,
    auto_update,
    cli_update,
    i18n,
    profile_secrets,
    secrets_store,
)

# Comfortably above NARROW_BELOW so this stays a wide pin even if that
# threshold is ever raised.
_WIDE_COLUMNS = _present.NARROW_BELOW * 4


@pytest.fixture(autouse=True)
def _pin_wide_layout(monkeypatch):
    """``_present.layout_mode()`` caches its answer process-wide until
    :func:`ai_accounts._present.reset_layout_cache` is called, and —
    whenever the ``layout`` config key is left at its shipped default
    ``"auto"`` (true of almost every test in this suite, since almost none
    of them set that key) — it resolves by asking
    :func:`ai_accounts._present.terminal_width`, i.e. the ambient
    ``COLUMNS``/tty width of whatever is running the tests.

    Without pinning, any test that asserts on WIDE box-drawing output (which
    is most of this suite, written before ``layout`` existed) passes only by
    accident of the developer's terminal being >= ``NARROW_BELOW`` columns
    wide — and goes red under a narrower terminal, a narrow-``COLUMNS`` CI
    runner, or an ``ssh``/tmux session. A suite whose result depends on the
    window size of the machine it happens to run on is the actual defect:
    pin every test to a wide terminal by default here, once, so ambient
    width can never leak in. Tests that specifically exercise narrow mode
    opt in explicitly — either by passing ``mode="narrow"`` (which always
    wins, see ``_present.panel``/``accounts_table``/``config_menu.render``)
    or by patching ``COLUMNS`` themselves and calling
    ``reset_layout_cache()`` again inside the test.
    """
    monkeypatch.setenv("COLUMNS", str(_WIDE_COLUMNS))
    _present.reset_layout_cache()
    yield
    _present.reset_layout_cache()


@pytest.fixture(autouse=True)
def _no_tmux(monkeypatch):
    """``telegram_kit`` appends a "Tmux: <session>" line to every Telegram
    message when ``TMUX`` is set, so the payload tests fail for anyone running
    pytest inside tmux. Same rule as the width pin above: ambient terminal
    state must not decide a test's result."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)


@pytest.fixture(autouse=True)
def _no_first_run_migration(monkeypatch):
    """Every wrapped ``main()`` runs the post-upgrade first-run check, which
    moves legacy stores under the *real* HOME and can re-register the real
    LaunchAgent / scheduled task. Off for the whole suite; the migration
    tests delete this inside their own throwaway HOME."""
    monkeypatch.setenv("AI_ACCOUNTS_NO_AUTO_MIGRATE", "1")


@pytest.fixture(autouse=True)
def _no_real_update_job(monkeypatch):
    """Saving an update setting registers an OS job that installs software. A test
    that saves it (cycling every menu row does) must never do that for real;
    the tests of each job put its real ``sync`` back over a fake scheduler."""
    for module in (auto_update, cli_update):
        monkeypatch.setattr(module, "sync", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_real_config(monkeypatch, tmp_path):
    """Point every test at a throwaway config file instead of the real
    ``~/.ai-accounts/config.json``.

    Found while chasing the layout-pinning bug: a handful of tests (this
    file's own included, via ``cs.parse_value``/``i18n.t`` reading
    ``i18n.current_language()``) never override ``AI_ACCOUNTS_CONFIG_JSON``
    themselves, so they silently read whatever is really on disk on the
    machine running the suite — e.g. a real ``language: "zh-TW"`` — and,
    because :func:`ai_accounts.i18n.current_language` is process-wide
    ``lru_cache``d, poison every later test in the same run too. Same root
    cause as the layout cache and the locale pin above: a test's outcome
    must not depend on ambient machine state. Most test classes already
    self-isolate with their own ``AI_ACCOUNTS_CONFIG_JSON`` override (see
    ``_ConfigMixin`` in ``test_ai_accounts.py``) — this is just that same
    pattern made the default for the handful that don't, via a fresh path
    per test so no two tests can see each other's writes either.
    """
    monkeypatch.setenv("AI_ACCOUNTS_CONFIG_JSON", str(tmp_path / "ai-accounts-config.json"))
    i18n.refresh()
    yield
    i18n.refresh()


@pytest.fixture(autouse=True)
def _isolate_real_keychain(monkeypatch):
    """Back the secret store with a per-test dict instead of the real keychain.

    Same reasoning as ``_isolate_real_config`` above, with teeth: secrets now
    round-trip through :mod:`ai_accounts.secrets_store`, so without this a test
    calling ``save_config({"telegram_bot_token": ...})`` would write a
    placeholder into the developer's own login keychain (and prompt for access
    on CI). Patching the three backend calls rather than the module's public
    functions keeps the env-var precedence and refuse-when-unavailable logic
    under test — only the storage underneath is faked.

    Only ``secrets_store``'s own handle on ``_utils`` is swapped, never
    ``_utils`` itself — ``test_cross_platform.py`` tests the real
    ``go_keyring_*`` dispatchers and must still see them.

    A test that wants the "no credential store on this machine" branch sets
    ``fake.unavailable = "reason"``.
    """

    class _FakeStore:
        def __init__(self) -> None:
            self.slots: dict[tuple[str, str], str] = {}
            self.unavailable = ""

        def go_keyring_available(self):
            return (False, self.unavailable) if self.unavailable else (True, "")

        def go_keyring_read(self, service, account):
            return self.slots.get((service, account))

        def go_keyring_write(self, service, account, secret):
            self.slots[(service, account)] = secret
            return True

        def go_keyring_delete(self, service, account):
            return self.slots.pop((service, account), None) is not None

    fake = _FakeStore()
    monkeypatch.setattr(secrets_store, "u", fake)
    return fake


class FakeProfileStore:
    """Dict-backed stand-in for ``profile_secrets._store``.

    ``unavailable = True`` makes ``set`` fail and the availability check report
    no store. ``gets`` counts reads so tests can assert the memo works.
    """

    def __init__(self) -> None:
        self.slots: dict[str, str] = {}
        self.unavailable = False
        self.gets = 0

    def get(self, key: str) -> str:
        self.gets += 1
        return "" if self.unavailable else self.slots.get(key, "")

    def set(self, key: str, value: str) -> bool:
        if self.unavailable:
            return False
        if not value:
            return self.delete(key)
        self.slots[key] = value
        return True

    def delete(self, key: str) -> bool:
        return self.slots.pop(key, None) is not None


@pytest.fixture(autouse=True)
def _isolate_profile_store(monkeypatch, tmp_path):
    """Back :mod:`ai_accounts.profile_secrets` with a per-test dict and tmp root.

    Only profile_secrets' own handle, availability check, root dir and chunk
    size are swapped — never ``telegram_kit.backend``/``_detect_backend``/
    ``shutil.which``: ``backend()`` is ``lru_cache``d process-wide, so patching
    it would leak into every later test. The memo cache and the once-per-process
    plaintext warning are reset so tests cannot see each other's state.
    """
    fake = FakeProfileStore()
    monkeypatch.setattr(profile_secrets, "_store", fake)
    monkeypatch.setattr(profile_secrets, "_available", lambda: not fake.unavailable)
    monkeypatch.setattr(profile_secrets, "_root", lambda: tmp_path / "ai-accounts-root")
    monkeypatch.setattr(profile_secrets, "_chunk_size", lambda: 0)
    monkeypatch.setattr(profile_secrets, "_cache", {})
    monkeypatch.setattr(profile_secrets, "_warned", False)
    return fake


@pytest.fixture
def profile_store(_isolate_profile_store):
    """The fake profile-secret store for tests that want to inspect or break it."""
    return _isolate_profile_store
