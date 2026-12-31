## [0.36.3] - 2026-12-31

### 🐛 Bug Fixes

- **agy:** Use the official login command

### 🧪 Testing

- **agy:** Isolate login from the host keyring
## [0.36.2] - 2026-12-30

### 🐛 Bug Fixes

- **autoswitch:** Check quota after codex and claude failures
- **agy:** Recheck remaining quota windows after reset
- **autoswitch:** Repair integrations after upgrades

### 📚 Documentation

- **claude:** Require upgrade verification
## [0.36.1] - 2026-12-23

### 🐛 Bug Fixes

- **claude:** Keep usage correct during 429s
- **keychain:** Store long secrets without truncation
- **usage:** Keep last reading when a query fails

### 📚 Documentation

- **readme:** Count refused requests as replies
- **release:** Require english release notes
- **readme:** Correct what --json shows after a 429
## [0.36.0] - 2026-12-22

### 🚀 Features

- **auto-update:** Update itself from an os job
- **cli-update:** Update agent clis on a schedule
- **notify:** Give update messages one layout
- **cli-update:** Check for updates hourly
- **auto-update:** Turn on by default

### 🐛 Bug Fixes

- **config:** Name what each update setting acts on
- **config:** Keep the menu frame intact on save
- **auto-update:** Finish the setup by itself
- **notify:** Name only a detected package manager
- **migrate:** Own jobs under either python name
- **cli-update:** Skip clis that cannot run
- **cli-update:** See through shell wrapper scripts
- **auto-update:** Keep automatic updates opt-in
- **cli-update:** Skip untrusted saved PATH entries

### 🚜 Refactor

- **autoswitch:** Let scheduler take any job

### 📚 Documentation

- **readme:** Show the reset voucher expiry reminder
- **cli-update:** Note what the PATH check leaves out
- **readme:** Show the update notifications

### ⚙️ Miscellaneous Tasks

- **claude:** Add project release command
## [0.35.2] - 2026-12-21

### 🐛 Bug Fixes

- **claude:** Preserve live login during refresh
## [0.35.1] - 2026-12-09

### 🐛 Bug Fixes

- **codex:** Reload shared daemon on autoswitch
## [0.35.0] - 2026-12-08

### 🚀 Features

- **quota:** Improve reset detection

### 🐛 Bug Fixes

- **autoswitch:** Check quota on each timer tick
- **codex:** Handle slow daemon restarts
## [0.34.1] - 2026-12-03

### 🐛 Bug Fixes

- **codex:** Probe live login for autoswitch
- **autoswitch:** Use live credentials across providers
## [0.34.0] - 2026-12-02

### 🚀 Features

- **autoswitch:** Support either quota window
- **codex:** Add business workspace support

### 🐛 Bug Fixes

- **copilot:** Show cached plan in switch picker
- **config:** Clarify 1 week quota window labels
## [0.33.0] - 2026-11-19

### 🚀 Features

- **accounts:** Verify token owner via oauth profile endpoint
- **accounts:** Align claude and codex switch pickers
- **present:** Highlight active profile in switch picker
- **present:** Share switch layout with remove picker

### 🐛 Bug Fixes

- **usage:** Surface retry-after delay in http 429 error display

### 🚜 Refactor

- **present:** Add switch_layout param and unify picker column display

### 📚 Documentation

- Update switch picker description to reflect column and color changes
- Document ACTIVE marker in switch picker
- Describe shared remove and switch picker

### 🧪 Testing

- **accounts:** Cover token-owner profile saves
- **usage:** Cover 429 retry-after display
- Add coverage for switch picker layout and cached-plan display
## [0.32.0] - 2026-11-13

### 🚀 Features

- **claude:** Show Fable weekly usage column
## [0.31.0] - 2026-11-11

### 🚀 Features

- **autoswitch:** Attach card photo to switched notice

### 📚 Documentation

- **readme:** Show photo layout in switched examples
## [0.30.0] - 2026-11-09

### 🚀 Features

- **notify:** Send telegram notices as a photo
- **quota-reset:** Attach card to expiry reminders
- **quota-reset:** Remind again in final 6 hours

### 🐛 Bug Fixes

- **quota-reset:** Skip expiry reminder when notify off

### 📚 Documentation

- **readme:** Describe voucher expiry photo message
## [0.29.1] - 2026-11-06

### 🐛 Bug Fixes

- **migrations:** Re-check warnings in migrate status
- **hooks:** Write claude hook interpreter as $HOME

### 📚 Documentation

- **readme:** Note $HOME in the claude hook command
## [0.29.0] - 2026-11-05

### 🚀 Features

- **update:** Automatically repair timer and hooks for all AI CLIs
- **migrations:** Versioned, crash-safe upgrade migrations and repair

### 🐛 Bug Fixes

- **claude:** Preflight refresh and safeguard credential activation
- **claude:** Reject stale OAuth refresh results on live credential drift
- **setup:** Verify integration install before reporting success
- **codex:** Refresh destination before switching and guard keychain writes
- **antigravity:** Preflight parked OAuth account before keyring rotation
- **grok:** Preflight expired OAuth snapshots before active login writes
- **setup:** Surface failed launchd cron and task scheduler registration
- **migrations:** Never undo another process's move; own-venv is not installed

### 🚜 Refactor

- **accounts:** Expose each provider's profile store paths

### 📚 Documentation

- **readme:** Refresh list demo with codex/claude reset and credit columns
- **readme:** Show every provider in the list demo
- **readme:** Add telegram notification examples
- **readme:** Use markdown images for telegram demos
- **readme:** Show re-login report, output layout and table style as fake-data screenshots
- **claude:** Explain safe switch preflight and scheduled token maintenance
- **update:** Explain automatic installation and provider-specific auth safety
- **migrations:** Document upgrade lifecycle, recovery and ownership
- **migrations:** Describe rollback scope, Ctrl-C and kept backups

### 🧪 Testing

- **claude:** Cover safe switch preflight and keychain failure
- **claude:** Reject stale token refresh during concurrent CLI rotation
- **update:** Isolate mocked upgrades from system integration changes
- **update:** Require automatic integration repair after successful upgrades
- **update:** Align integration test imports with Ruff
- **auth:** Require OAuth preflight before switching active AI logins
- **auth:** Require OAuth preflight before switching active AI logins
- **auth:** Require OAuth preflight before switching active AI logins
- **setup:** Validate verified installation in existing command test
- **codex:** Align expired-login regressions with safe preflight policy
- **antigravity:** Expect safe refusal on revoked or unavailable credentials
- **setup:** Require scheduler installation failures to propagate
## [0.28.6] - 2026-10-30

### 🐛 Bug Fixes

- **gemini:** Accept 5h quota window
## [0.28.5] - 2026-10-29

### ⚙️ Miscellaneous Tasks

- **release:** Publish to PyPI via trusted publishing
## [0.28.4] - 2026-10-29

### 🐛 Bug Fixes

- **claude:** Keep live session valid on save/refresh
- **codex:** Never push stale auth over newer keychain
- **grok:** Keep rotated live auth on cli refresh
- **claude:** Match active profile by email fallback
## [0.28.3] - 2026-10-29

### 🐛 Bug Fixes

- **config:** List reset interval under reset notify
## [0.28.2] - 2026-10-28

### 🐛 Bug Fixes

- **timer:** Scan for quota resets on every tick
## [0.28.1] - 2026-10-28

### 🐛 Bug Fixes

- **codex:** Refresh active profile from live auth
## [0.28.0] - 2026-10-27

### 🚀 Features

- **notify:** Remind before reset vouchers expire

### 🐛 Bug Fixes

- **config:** Move reset interval to notifications

### 📚 Documentation

- **readme:** Refresh list and config demos with fake data
## [0.27.1] - 2026-10-22

### 🐛 Bug Fixes

- **grok:** [**breaking**] Drop expires column, fold live token

### 📚 Documentation

- Scope repository guidance
## [0.27.0] - 2026-10-20

### 🚀 Features

- **timer:** Add timer_interval_min, cheap 5-min tick

### 📚 Documentation

- **timer:** Document timer_interval_min and cheap tick

### ⚙️ Miscellaneous Tasks

- **lint:** Enable ruff I, UP, B023, B904
## [0.26.2] - 2026-10-19

### 🚜 Refactor

- **update:** Check releases via update-kit
## [0.26.1] - 2026-10-19

### 💼 Other

- **deps:** Bump update-kit to 0.2.2

### 📚 Documentation

- Add refresh restart follow-up task
## [0.26.0] - 2026-10-16

### 🚀 Features

- **codex:** Restart daemon on profile switch
- **update:** Restore the interactive update prompt

### 💼 Other

- **deps:** [**breaking**] Bump update-kit to 0.2.1
## [0.25.0] - 2026-10-15

### 🚀 Features

- **update:** Add <cmd> update via update-kit and a one-line hint

### 🐛 Bug Fixes

- **list:** Clarify reset column labels
- **timer:** Warn about launchd-blocked sources
- **update:** Hint wait outlasts lookup, keep Ctrl-C quiet, refuse update args, config-only language

### 💼 Other

- **deps:** Resolve update-kit from PyPI

### 📚 Documentation

- Track refresh token expiry investigation
- Use home-relative log path

### 🧪 Testing

- **gemini:** Cover optional tier fields
- Stub the credential-store gate in command-surface tests
## [0.24.0] - 2026-10-11

### 🚀 Features

- **grok:** Auto-switch on the weekly quota window
- **config:** Offer timer install for reset notifications
- **usage:** Show reset vouchers and expiry for Codex and Claude
- **devin:** Add devin-accounts with quota autoswitch
- **opencode:** Add opencode-accounts with autoswitch
- Register devin and opencode providers
- **list:** Stack voucher expiries one per line
- **list:** Fall back to cards when table is too wide
- **claude:** Show extra-usage credits column
- **list:** Share auth expiry cell across tools
- **list:** Stack cell parts before card fallback
- **claude:** Show credits reset as time left
- **cli:** Suggest closest command on typos
- **list:** Show same acct in every tool's list

### 🐛 Bug Fixes

- **copilot:** Verify env-var token precedence
- **devin:** Keep session token prefix in api key
- **list:** Keep narrow cards free of column padding
- **opencode:** Hide MCP server credentials from logins
- **devin:** Read remaining quota percent
- **devin:** Restore login when login-switch fails

### 💼 Other

- Derive version from __version__

### 🚜 Refactor

- **utils:** Share usage-parse and atomic-write helpers
- **list:** Share state column via state_cells

### 📚 Documentation

- Clarify cross-platform guidance
- **readme:** Add Copilot list performance row
- **readme:** Fix copilot autoswitch and config notes
## [0.23.6] - 2026-10-08

### 🐛 Bug Fixes

- **update:** Show ctrl+c skip shortcut
## [0.23.5] - 2026-10-08

### 🐛 Bug Fixes

- **quota-reset:** Watch grok weekly/build windows
- **gemini:** Respect explicit quota windows
## [0.23.4] - 2026-10-06

### 🐛 Bug Fixes

- **ci:** Pin ruff lint rules to pre-0.16 defaults
## [0.23.3] - 2026-10-06

### ⚙️ Miscellaneous Tasks

- Add Dependabot config (github-actions, uv)
## [0.23.2] - 2026-10-03

### 💼 Other

- **deps:** Require telegram-kit 0.2.2
## [0.23.1] - 2026-10-03

### 🐛 Bug Fixes

- **copilot:** Report revoked tokens in relogin alert

### 📚 Documentation

- **todo:** Add codex/claude reset voucher item
- **todo:** Split copilot credential store item

### 🧪 Testing

- **copilot:** Skip mode check on non-posix
## [0.23.0] - 2026-10-02

### 🚀 Features

- **agy:** Add api-schema command
- **copilot:** Support keyring-core and plaintext

### 🐛 Bug Fixes

- Guard against foreign agy keyring tokens
- **agy:** Ignore status reply sent before login
- Protect config secrets and temp writes
- **copilot:** Wire autoswitch into engine and timer

### 🧪 Testing

- **gemini:** Reuse active credentials in switch test
## [0.22.0] - 2026-09-30

### 🚀 Features

- Add version command support

### ⚙️ Miscellaneous Tasks

- Ignore .codegraph/ directory
- **release:** Bump version to 0.22.0
## [0.21.2] - 2026-09-29

### 🐛 Bug Fixes

- **ai-accounts:** Restart active systemd timer

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.21.2
- **release:** Include uv.lock in 0.21.2
## [0.21.1] - 2026-09-29

### 🧪 Testing

- Ignore tmux env so Telegram payload tests are hermetic
- **codex:** Build shared auth payload once to avoid clock-tick flake

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.21.1
## [0.21.0] - 2026-09-29

### 🚀 Features

- **notify:** Show how long ago a quota reset happened
- **quota-reset:** Count windows by provider
- Add launchd footer helper

### 🐛 Bug Fixes

- Include scheduler name in autoswitch notifications

### 📚 Documentation

- **changelog:** Release v0.21.0

### ⚙️ Miscellaneous Tasks

- Replace personal identity with project name
- Update author attribution
## [0.20.0] - 2026-09-28

### 🚀 Features

- **menu:** [**breaking**] Replace r reset-all with d/D confirm-and-reset

### 📚 Documentation

- **changelog:** Release v0.20.0
## [0.19.1] - 2026-09-28

### 🐛 Bug Fixes

- **switch:** Don't fail switch when the credential store is unavailable
- **claude:** Migrate bare-shape legacy profiles too
- **secrets:** Refuse a torn chunk reassembly instead of returning it
- **test:** Stop the switch regression tests from touching the real store
- **secrets:** Torn-reassembly check covers the whole secrets blob
- **claude:** Don't crash rewrapping a bare profile in a read-only dir

### 📚 Documentation

- **changelog:** Release v0.19.1
## [0.19.0] - 2026-09-28

### 🚀 Features

- **codex:** Keep profile tokens in the OS credential store
- **claude:** Keep profile tokens in the OS credential store
- **agy:** Keep profile tokens in the OS credential store
- **grok:** Store profile tokens in the OS credential store
- **vibe:** Store profile tokens in the OS credential store
- **copilot:** Keep profile tokens in the OS credential store

### 🐛 Bug Fixes

- **profile-secrets:** Make multi-chunk keychain rewrites crash-safe
- **test-keyboard-interrupt:** Wait for signal readiness instead of a fixed sleep
- **doctor:** Judge migrated profiles by the secrets marker

### 📚 Documentation

- **readme:** Explain where profile secrets live
- **help:** Stop claiming saved profiles unconditionally hold tokens
- **changelog:** Release v0.19.0

### 🧪 Testing

- **codex:** Read fake-store values through the chunk-head parser
- Guard chmod assertions on non-posix systems
## [0.18.0] - 2026-09-28

### 🚀 Features

- **profile-secrets:** Store profile tokens securely
- **config:** Cap telegram token/chat id field length

### 🐛 Bug Fixes

- **keychain:** Stop decoding numeric secrets as hex
- **autoswitch:** Include launchd label in timer alerts
- **test-profile-secrets:** Skip unix mode checks on Windows CI

### 📚 Documentation

- **changelog:** Release v0.18.0

### 🧪 Testing

- **profile-secrets:** Pin backend label for CI determinism
## [0.17.1] - 2026-09-27

### 💼 Other

- **deps:** Bump telegram-kit to v0.1.4

### 📚 Documentation

- **readme:** Document shared commands across provider tools
- **changelog:** Release v0.17.1

### 🧪 Testing

- **update-check:** Guard every console script runs the check
## [0.17.0] - 2026-09-27

### 🚀 Features

- **cli:** Accept --command as alias for command

### 📚 Documentation

- **changelog:** Release v0.17.0
## [0.16.0] - 2026-09-27

### 🚀 Features

- **update-check:** Show release notes link in update prompt

### 📚 Documentation

- **changelog:** Release v0.16.0
## [0.15.2] - 2026-09-26

### 📚 Documentation

- **changelog:** Release v0.15.2
## [0.15.1] - 2026-09-26

### 🐛 Bug Fixes

- **ci:** Drop --no-index from wheel-install checks
- **ci:** Use --offline instead of --no-index for wheel checks
- **ci:** Validate wheel by reinstalling into the locked venv, not offline

### 💼 Other

- **deps:** Use telegram-kit>=0.1.3 from PyPI

### 📚 Documentation

- **changelog:** Release v0.15.1
- **changelog:** Release v0.15.1

### ⚙️ Miscellaneous Tasks

- **changelog:** Remove stray unreleased v0.15.1 entry
## [0.15.0] - 2026-09-26

### 🚜 Refactor

- **notify:** [**breaking**] Send telegram via telegram_kit

### 📚 Documentation

- **changelog:** Release v0.15.0
## [0.14.0] - 2026-09-26

### 🚀 Features

- **update-check:** Check github in background, not once a day
- Add interactive update prompt

### 📚 Documentation

- **changelog:** Release v0.14.0
## [0.13.1] - 2026-09-24

### 📚 Documentation

- **changelog:** Release v0.13.1

### 🧪 Testing

- Skip real-sigint test on windows
## [0.13.0] - 2026-09-24

### 🚀 Features

- Refresh AI account integrations
- Hint when a newer GitHub release is available

### 🐛 Bug Fixes

- **config-menu:** Correct Ctrl-C to Ctrl+C in footer hint

### 📚 Documentation

- **changelog:** Release v0.13.0

### 🧪 Testing

- Handle windows ctrl-c in subprocess test
## [0.12.0] - 2026-09-22

### 🚀 Features

- **grok:** [**breaking**] Show SuperGrok plan and weekly usage

### 🐛 Bug Fixes

- **gemini:** Require csrf token for agy pid lookup

### 📚 Documentation

- **changelog:** Release v0.12.0
## [0.11.1] - 2026-09-21

### 🚀 Features

- **cli:** Support --version for ai-accounts

### 📚 Documentation

- **changelog:** Release v0.11.1
## [0.11.0] - 2026-09-20

### 🚀 Features

- **config:** Keep the telegram bot token in the OS credential store

### 🐛 Bug Fixes

- **agy:** Derive names from terminal identity
- **copilot:** Report 100% usage for spent quotas
- **gemini:** Pass csrf token to agy for rpcs

### 🚜 Refactor

- **telegram:** Extract send into standalone module

### 📚 Documentation

- **changelog:** Release v0.11.0

### 🧪 Testing

- Anonymize refresh fixture

### ⚙️ Miscellaneous Tasks

- Add codex-resets.com research task
## [0.10.0] - 2026-09-12

### 🚀 Features

- **refresh:** Add notification source device
- **autoswitch:** Add device label to switch notifications
- **quota-reset:** Detect and notify on quota window reset
- **quota-reset:** Watch agy via its usage cache
- **quota-reset:** Detect off-schedule resets
- **timer:** Add a boot-time tick to the cron path
- **quota-reset:** Ignore plan changes as resets
- **notifications:** Add source device labels
- **usage:** Right-align remaining quantity column

### 🐛 Bug Fixes

- **quota-reset:** Catch an early reset already in use
- **quota-reset:** Corroborate early resets by jump
- **quota-reset:** Trust a fall when the deadline held
- **test:** Stop two windows CI flakes
- **i18n:** Label hourly quota window as 5h
- **security:** Harden OIDC discovery, security-quote, and profile sanitization
- **usage:** Align entitlement fractions in usage cells

### 📚 Documentation

- Lead readme with demos and quick links
- **TODO:** Add future work item for quota-reset notifications
- **readme:** Clarify profile command examples
- **quota-reset:** Plan, spec, and README/TODO updates
- Document agy quota-reset coverage
- Document off-schedule reset detection
- Explain reset detection under periodic scans
- Cover deadline jumps and boot-time ticks
- Record the per-provider reset shapes
- Record plan changes as a non-reset case
- Add the quota-reset case table
- Clarify windows profile permissions behavior

### 🧪 Testing

- **quota-reset:** Cover detection engine and timer gate
- **quota-reset:** Cover agy cache collection
- **quota-reset:** Cover off-schedule resets
- **quota-reset:** Cover a reset already being used
- **quota-reset:** Pin both providers' reset shapes
- **quota-reset:** Pin plan changes as not-a-reset
- **quota-reset:** Guard the mode check, not the whole test

### ⚙️ Miscellaneous Tasks

- **release:** Finalize 0.9.0 metadata
- **release:** Bump version to 0.10.0
## [0.9.0] - 2026-09-09

### 🚀 Features

- **copilot:** Show ai credit balances

### 🐛 Bug Fixes

- **copilot:** Avoid keychain reads in lists

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.9.0
## [0.8.0] - 2026-09-08

### 🚀 Features

- **providers:** Add centralized provider registry
- **cli:** Add --json output for list and usage
- **doctor:** Add ai-accounts doctor health check
- **copilot:** Add github copilot as sixth provider
- **cli:** Wire json, doctor, and copilot into umbrella
- **doctor:** [**breaking**] Flag a provider whose own shim is missing

### 🐛 Bug Fixes

- **config-menu:** Clamp wide box width to the terminal
- **copilot:** Read the login the way the cli stores it
- **ci:** Stabilize doctor tests across platforms

### 🚜 Refactor

- **cli:** Dedupe the --json empty-list branch

### 📚 Documentation

- Use help alias in command examples
- Document json, doctor, and copilot support
- **changelog:** Release v0.8.0

### ⚙️ Miscellaneous Tasks

- **todo:** Reconcile copilot checklist
## [0.7.0] - 2026-09-07

### 🚀 Features

- **config:** Add config export/import for settings portability
- **i18n:** Localize help output for every ai-accounts CLI
- **cli:** Colorize help text and per-provider list headers
- **config:** Add modern/classic table_style setting
- **cli:** Stripe help command lists, fix band edge bleed
- **config:** Show boolean settings as a localized On/Off toggle
- **config:** Default agy_list_cached_usage to true
- **config-menu:** Live-preview table_style in the config menu
- **config-menu:** Draw the style demo in the right-hand gutter

### 🐛 Bug Fixes

- **config:** File token_refresh under General group
- **ci:** Re-upload release assets if tag release exists
- **ci:** Verify tag on remote before release asset upload too
- **i18n:** Clarify agy list/config cache wording
- **i18n:** Clarify agy list cache-footer wording
- **i18n:** Clarify agy list cache-count and hint text
- **i18n:** Reword awkward causative in cache hint

### 💼 Other

- **agy:** Localize list command's usage-freshness footers
- **agy:** Localize list cache footer, add disable hint

### 🚜 Refactor

- **i18n:** Drop default= that duplicate the catalogue

### 📚 Documentation

- Sync README with login-switch, install-timer, language
- Add todo list for copilot integration

### 🎨 Styling

- **cli:** Drop emoji from list headers, orange for claude
- **cli:** Highlight commands in agy list footer notes

### ⚙️ Miscellaneous Tasks

- Notify telegram on failed pushes
- **release:** Bump version to 0.7.0
## [0.6.0] - 2026-09-07

### 🚀 Features

- **agy:** Add cached-list mode for agy-accounts list

### 🐛 Bug Fixes

- **test:** Commit the wide-output golden fixture
- **grok:** Refresh active profile from live auth, not stale copy
- **autoswitch:** Detect hooks by owner, not interpreter path
- **agy:** Query active account live in cached mode
- **config:** [**breaking**] Scope settings and fix windows hooks

### 📚 Documentation

- Delegate codex guidance to claude.md

### ⚡ Performance

- **agy:** Reduce repeated usage queries

### 🧪 Testing

- Verify concurrent list usage stays aligned

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.6.0
## [0.5.0] - 2026-09-03

### 🚀 Features

- **config:** Add layout setting for narrow-terminal output
- **present:** Render a narrow stacked layout for phone-width terminals
- **config:** Reflow the interactive menu for narrow terminals

### 🐛 Bug Fixes

- **i18n:** Remove used-vs-left ambiguity in no_candidate wording
- **cli:** Forward the terminal width to provider subprocesses

### 📚 Documentation

- Document the layout setting
- **changelog:** Release v0.5.0

### 🧪 Testing

- Pin wide output to golden
## [0.4.0] - 2026-09-01

### 🚀 Features

- **config:** [**breaking**] Clamp switch threshold, sync help text
- **config:** Live-preview threshold edits, floor on empty
- **config:** Calculator-style numeric input for threshold field

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.4.0
## [0.3.1] - 2026-08-26

### 📚 Documentation

- **changelog:** Release v0.3.1

### ⚙️ Miscellaneous Tasks

- Ignore .omc directory
## [0.3.0] - 2026-08-25

### 🚀 Features

- **timer:** [**breaking**] Report revoked profiles by provider

### 🐛 Bug Fixes

- **keychain:** Stop silently storing empty secrets
- **agy:** Skip redundant keychain writes

### 📚 Documentation

- **changelog:** Release v0.3.0

### 🧪 Testing

- **keychain:** Guard oauth token exposure
## [0.2.1] - 2026-08-23

### 🐛 Bug Fixes

- Secure cross-platform CI and credentials

### 📚 Documentation

- Add list and config demos to readme
- Update config demo gif

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.2.1
## [0.2.0] - 2026-08-23

### 🚀 Features

- **agy:** Measure candidate quota when the slot is free

### 🐛 Bug Fixes

- **autoswitch:** Try the next candidate on a failed switch
- **agy:** Skip candidates a blind switch cannot use

### 📚 Documentation

- Move common workflow example after umbrella command
- Document candidate order and the agy exception
- Document agy's two candidate-measuring modes

### ⚙️ Miscellaneous Tasks

- **release:** Bump version to 0.2.0
## [0.1.0] - 2026-08-22

### 🚀 Features

- **utils:** Cross-platform clipboard, dependency mgmt, and ANSI support
- **vcadd:** Add vChewing user dictionary helper command
- **vcadd:** Git sync with auto union-conflict resolution
- **codex-accounts:** Add multi-profile codex cli account manager
- **utils:** Add ensure_python_package helper and codex install hint
- **codex:** Add refresh and sync commands
- **codex-accounts:** Add interactive switch
- **accounts:** Add gemini profile quota tracking
- **agy-accounts:** [**breaking**] Use ai-accounts profile store
- **claude-accounts:** Add claude profile manager
- **codex-accounts:** Show chatgpt plan tier
- **codex-accounts:** [**breaking**] Central profile store
- **ai-accounts:** Add all-provider account lister
- **claude-accounts:** Show account email in list
- **ai-accounts:** [**breaking**] Forward all subcommands to every provider
- **accounts:** Capitalize plan label first letter in list output
- **accounts:** Color-code PLAN column by tier rank
- **accounts:** Show spinner while list fetches usage
- **accounts:** Show account name in antigravity usage spinner
- **accounts:** Unify list spinner labels; tighten agy readiness poll
- **accounts:** Stream ai-accounts list results as they land
- **accounts:** Add grok-accounts CLI account manager
- **present:** Unify save/refresh/sync success UI
- **towebp:** Add quality flag for conversion
- **ai-accounts:** Add usage command for active account only
- **ai-accounts:** Remove/save parity + help alias
- **autoswitch:** Switch AI accounts automatically on low quota
- **config:** Add stdlib raw-mode key reader
- **config:** Add interactive config menu
- **config:** [**breaking**] Open interactive menu on all five clis
- **config:** Group menu settings and show inline help
- **autoswitch:** Pick weekly quota by default, 5h opt-in
- **config:** Register the OS timer when enabled toggles
- **vibe-accounts:** Add vibe as a fifth managed provider
- **autoswitch:** Add explicit setup lifecycle
- **accounts:** Share oauth-refresh and atomic-write helpers
- **accounts:** Direct oauth/oidc refresh for antigravity and grok
- **config:** Add token_refresh flag and wire the timer to it
- **config:** Show installed version in config panel title
- **agy-accounts:** Support Windows and Linux credential stores
- **i18n:** Add language setting and redesign notifications
- **i18n:** Translate the whole config menu, drop notification frames
- **notify:** Sound on desktop notifications, inert on click
- **notify:** Prefer terminal-notifier on macOS, verify delivery
- **i18n:** [**breaking**] Drop the "system" language menu option
- **config:** [**breaking**] Autosave the config menu, add r reset

### 🐛 Bug Fixes

- **readme:** Replace hardcoded v0.1.0 with vX.Y.Z placeholder
- **vcadd:** Use TextInputMenuAgent, add timeout
- **codex_accounts:** Mirror auth writes to macOS keychain on switch
- **codex_accounts:** Correct usage display and token persistence
- **codex_accounts:** Stabilize profile switching
- **codex-accounts:** Refresh current usage
- **codex-accounts:** Quiet cancelled login
- **agy-accounts:** [**breaking**] Migrate login to antigravity
- **agy-accounts:** [**breaking**] Use official agy sessions
- **agy-accounts:** Stabilize quota process cleanup
- **agy-accounts:** Detect quota listener ports
- **agy-accounts:** [**breaking**] Stabilize login and list
- **agy-accounts:** Mark refreshable auth
- **gemini:** Rename auth column to session
- **platform:** Support clean cross-platform setup
- **agy-accounts:** Show real subscription tier in PLAN
- **claude-accounts:** Treat token-endpoint 401/403 as revoked, not transient
- **utils:** Fall back to ascii spinner on non-braille terminals
- **ci:** Sync lockfile version
- **ci:** Correct cross-platform assumptions
- **ci:** Enable utf-8 on windows
- **claude-accounts:** Send real User-Agent on token refresh
- **present:** Guard empty column set; document no-redaction contract
- **agy:** Save login after keyring update
- **login-switch:** Reject ide-restored session, add timeout
- **ai-accounts:** Centralize profile storage
- **agy-accounts:** Backfill email so save/login-switch show account
- **present:** Count terminal columns for CJK table widths
- **autoswitch-timer:** Harden install against real-world paths
- **vibe-accounts:** Finish ai integration
- **config:** Stabilize and color menu
- **vibe:** Read and write the credential store vibe actually uses
- **autoswitch:** Import ai_accounts in the timer
- **tests:** Make Windows CI portable for autoswitch/oauth tests
- **tests:** Pin agy keyring tests to the mocked security path
- Rewrite stale autoswitch hooks

### 💼 Other

- **deps:** Add pytest to dev dependencies

### 🚜 Refactor

- **vcadd:** Remove explicit reload; vChewing auto-reloads via FSEvents
- **ai-accounts:** [**breaking**] Rename codex_usage to usage_format
- **grok-accounts:** Align output with sibling tools
- **present:** Extract shared presentation module from codex-accounts
- **agy-accounts:** Adopt shared _present presentation module
- **grok-accounts:** [**breaking**] Adopt shared _present module; fix picker + Ctrl-C handling
- **claude-accounts:** Adopt shared _present presentation module
- **ai-accounts:** Dedup no-active-account warning
- **config:** Derive defaults from a field schema
- [**breaking**] Make ai-accounts standalone

### 📚 Documentation

- **changelog:** Release v0.1.0
- **readme:** Switch install to tokenless public HTTPS URL
- **readme:** Document cross-platform clipboard and runtime support
- **readme:** Group zsh aliases by category
- **readme:** Document codex-accounts tool
- Add claude.md project guidance
- Update codex accounts list example
- **readme:** Fix demo lab duration
- **readme:** Clarify codex-accounts profiles
- **changelog:** Release v0.5.1
- **changelog:** Release v1.0.0
- **agy-accounts:** Add output section for list, who, and switch commands
- **readme:** Document central ~/.ai-accounts profile store
- **claude.md:** Require README sync on user-visible changes
- **readme:** Document codex-accounts PLAN column
- **claude.md:** Note claude_usage.py in shared-helper map
- Reflect usage_format rename and ai-accounts forwarding
- **readme:** Capitalize plan labels in list examples
- Record why agy-accounts list can't parallelize usage fetches
- Spec for ai-accounts list per-provider progress rows
- Link agy-parallel-limitation from agy-accounts list
- **grok-accounts:** Fix switch-panel overclaim; neutralize profile names in list example
- Require placeholder data in test fixtures
- Record the credential hot-reload spike findings
- **config:** Document the interactive config menu
- Record how to add a config setting
- **config:** Correct the config menu mockup
- **changelog:** Release v3.0.0
- **config:** Document switch_window and timer auto-registration
- Document token refresh across all four account tools
- **config:** Clarify agy_blind_switch help text
- **readme:** Document the language key and message formats
- **readme:** Unframed notifications and the language row
- **readme:** Document the terminal-notifier notification path
- Add prerequisites to README
- **readme:** Document config menu autosave and r reset
- Document the standalone project

### ⚡ Performance

- **accounts:** Fetch usage in parallel across profiles

### 🎨 Styling

- Translate remaining chinese messages to english

### 🧪 Testing

- Add cross-platform clipboard and dependency-check tests
- **cross-platform:** Pin resolve_account_dir behavior
- **present:** Sentinel-leak and shared-grammar coverage across account tools
- **config:** Cover config menu autosave and reset

### ⚙️ Miscellaneous Tasks

- Add MIT LICENSE and README License section
- **release:** Bump version to 0.2.0
- **release:** Bump version to 0.3.0
- **release:** Bump version to 0.3.1
- **release:** Bump version to 0.3.2
- **release:** Bump version to 0.3.3
- **release:** Bump version to 0.3.4
- **release:** Bump version to 0.3.5
- **release:** Bump version to 0.4.0
- Sync uv.lock to version 0.4.0
- Ignore claude installer state
- Ignore claude skills directory
- **release:** Bump version to 0.5.0
- **dev:** Add lint and type tools
- **release:** Bump version to 0.6.0
- **release:** Bump version to 0.7.0
- **release:** Prepare v1.0.0
- Ignore account profile stores
- **release:** Bump version to 2.0.0
- **release:** Bump version to 2.1.0
- **release:** Bump version to 2.2.0
- Ignore .omo directory
- **release:** Bump version to 2.3.0
- **release:** Bump version to 2.4.0
- **release:** Bump version to 3.0.0
- **release:** Bump version to 4.0.0
- Resync uv.lock with the released version bump
- **release:** Bump version to 5.0.0
