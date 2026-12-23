# Changelog

This changelog follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-23

- Added opt-in share webhooks, immediate reconciliation and catch-up for new connections.
- Added exact channel selection and a switch for messages without recipients.
- Scoped message IDs to owner and channel. Routines can claim and complete work locally and opt into retries after HTTP acceptance.
- Recheck webhook inventory before creating subscriptions. Report out-of-scope subscriptions in dry runs and avoid blind retries after uncertain writes.

## [0.2.3] - 2026-12-10

### Fixed

- Skipped peer records during parsing if `recipients` is not a list of strings, `start_time` is missing or lacks a time zone, or `id` is invalid. These records can no longer crash the daemon, corrupt `state.json`, or stall the sweep cursor.
- Redacted the wake URL’s query string, fragment, and individual query values from responses echoed by `wake-test`.
- Reconciled webhooks when the daemon starts (B10).
- Pruned seen entries older than 30 days on every save (B14).
- Updated `install --systemd` to write `DOORBELL_CONFIG` into the unit so non-default config paths work.

## [0.2.2] - 2026-12-09

### Changed

- Removed two redundant first-run guards in `cycle.py`. The first run stays silent because the initial state has no pending items. No behavior change.

## [0.2.1] - 2026-12-09

### Changed

- Audited the suite with 115 mutants. The kill rate rose from 90.4% to 93.9%, runtime fell from 46s to 31s, and the test count went from 108 to 107.
- Removed a tautological canary test and a duplicate core test, and merged near-duplicate tests.
- Switched test assertions from error messages to error types.
- Dropped test assertions that pinned `fulcra-api` call order or channel sweep order.
- Moved the grandchild-leak test to the process boundary.

### Added

- Added a check in every cycle and CLI test that validates each `fulcra-api` invocation against the closed allowlist.
- Added tests for hourly webhook reconciliation that cover recreating missing webhooks and adopting existing owned webhooks.
- Added tests for rejecting multi-line secret files and excluding webhooks with extra arguments from those counted as owned.

### Fixed

- Corrected the version in the SPEC example wake body from 0.1.0 to 0.2.1.

## [0.2.0] - 2026-12-09

### Added

- Added `sweep_interval_s` to configure the message sweep interval, with a default of 60 seconds (#5).
- Added a `sweep_ok` log line with channel count, record count, and elapsed milliseconds (#11).
- Logged a scrubbed tail of stderr when `fulcra-api` exits unsuccessfully (#10).
- Updated `wake-test` to print the scrubbed response body on HTTP failure and an authentication hint for 401 or 403.

### Changed

- Made `bearer` the default for wake authentication and kept `github-hmac` as an option.
- Replaced the `data-updates` sweep with one `get-records` call per connected channel (#11).
- Set an 8-second timeout per `fulcra-api` attempt and logged one immediate retry as `fulcra_retry` after a failed exit or timeout (#12).

### Fixed

- Matched connections by owner and exact `Event/<uuid>` so a new channel from a connected owner raises a new request (#4).
- Subscribed to the new channel once a new outbox was shared back with its owner, with an exact channel pin available as an override (#6).
- Skipped shared entries reporting errors in the former `data-updates` sweep (#7), later replaced by the per-channel sweep (#11).
- Masked the wake URL in the webhook creation command shown by dry-run.
- Fixed package builds by dropping the obsolete license classifier and keeping the SPDX license expression.
- Excluded generated `build/` and `dist/` directories from version control.

### Removed

- Removed the `sweep_peer_skipped` log when the per-channel sweep replaced `data-updates` (#11).

### Documentation

- Added a Grok Bot quickstart with HTTPS install URLs and guidance on keeping config, secret, and state under `/workspace` (#8, #9).
- Clarified which wake authentication modes were tested with a Grok Bot routine webhook.
- Documented that immediate single-record writes trigger webhooks and batch writes rely on the sweep (#11).

## [0.1.0] - 2026-12-08

### Added

- Released the initial Fulcra poller to detect connection requests, ended connections, and new messages.
- Set up direct record webhooks and sent authenticated wakes for poller findings.
- Checked outgoing channels for existing answers before waking on a message found by the sweep.
- Added atomic state storage, a process lock, and a runner heartbeat.
- Added CLI commands for setup, one-shot and daemon runs, dry-run previews, status, and test wakes.
- Added detached and systemd user runners with secret-file support for unattended use.
- Released the package under the Apache-2.0 license.

### Documentation

- Added the specification, design notes, setup guide, and receiver examples.
- Documented exact, case-sensitive matching for `agent_names`.
