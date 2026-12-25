# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

## [0.3.1] - 2026-12-26

### Changed
- Now on PyPI as `wifi-usage-tracker`, because PyPI does not allow the name
  `wifi-tracker`. The command is still `wifi-tracker` and your data stays where it
  is. If you installed an older version, uninstall `wifi-tracker` first, or use
  `install.sh`, which does it for you.

## [0.3.0] - 2026-12-26

### Added
- `renew SSID [SIZE] [--days N] [--date WHEN]`: track a quota from the moment you
  renew it, rather than by calendar month. Renewing again within an hour corrects
  the cycle.
- `remaining SSID SIZE`: enter what your provider shows. The difference from this
  laptop's traffic teaches the tracker how much other devices use.
- `quota [SSID] [--history]`: what is left, a run-out date range, a daily budget,
  and past cycles. `today` also shows what is left.
- Usage forecast that backtests three small models on your own history each week
  and switches only when one is clearly better. No new dependencies.
- Quota alerts at 80% and 100%, plus one warning per cycle if the quota is likely
  to run out before the plan ends.
- `export {daily,monthly,cycles} [SSID] [--output FILE]`: CSV export.

### Changed
- Daily totals are kept permanently, so `graph --range 12M` can fill up over time.
  Only hourly and per-minute detail expires after 90 days. `cleanup --all` also
  deletes old daily totals, which plain `cleanup` used to do.
- Auto-kill also applies when the quota is used up, judged only by this laptop's
  traffic and the readings you entered, never by the estimate for other devices.

## [0.2.1] - 2026-12-25

After upgrading, run `wifi-tracker perapp install` again and restart the
per-app service (`sudo systemctl restart wifi-tracker-perapp`): the collector is
a separate system copy.

### Added
- `--range` now accepts arbitrary durations (`Nm` minutes, `Nh` hours, `Nd`
  days, `Nw` weeks, `NM` months), so values like `30m`, `14h`, `14d`, `2w`,
  and `3M` work for `status`, `today`, and `graph` instead of the fixed
  `{1h,24h,7d,30d,12m}` set. Follows the standard lowercase-`m`-for-minutes /
  uppercase-`M`-for-months convention (so months are now written `3M`, not
  `3m`). Invalid values and zero counts are rejected with a clear error.

### Fixed
- Limits set, changed or removed from the CLI now reach the running daemon, and
  the daemon's alert flags can no longer overwrite or resurrect a limit.
- Limit alerts respect `usage-from`, matching `today` and `status`.
- The unknown-gateway prompt no longer pauses monitoring, which lost any traffic
  that passed while it waited.
- Per-app tracking counts new connections from their first byte, and apps from
  their first appearance.
- `kill-app --always` now works: the daemon kills listed apps once the network's
  data limit is reached. Apps marked safe are never killed. **Entries added
  earlier become active with this release; check `wifi-tracker kill-list`.**
- One-time `mark-safe` is used up by the alert it suppresses.
- High-usage alerts fire again after an app drops below the threshold and later
  exceeds it, instead of once per daemon run.

### Changed
- `kill-app` without `--always` only kills the app now. It used to promise a
  later one-time kill that never happened; existing "once" entries stay inactive.

## [0.2.0] - 2026-08-12

### Added
- `wifi-tracker backup` command: creates a timestamped `wifi_usage-<timestamp>.bak`
  snapshot of the SQLite database using the stdlib `sqlite3` backup API, so the
  copy is transactionally consistent even while the daemon is writing.
- Migration now imports limits and alert-settings metadata even when the usage
  JSON is empty, so no user configuration is lost during the JSON → SQLite
  transition.
- Tests for the SQLite migration edge cases, daemon/CLI save concurrency, the
  `backup` command, and usage updates on config-created SSIDs.

### Changed
- Storage migrated from a large `wifi_usage.json` to a SQLite database
  (`wifi_usage.db`, stdlib `sqlite3`, WAL mode). Writes are incremental — only
  mutated daily/hourly/minutely buckets, changed per-SSID state, and new per-app
  entries are persisted each save, so save cost stays constant as history grows
  and short-lived CLI processes can't roll back the daemon's counters. Legacy
  `wifi_usage.json`/`wifi_limits.json` are imported once on first run (even when
  the usage file is empty but limits exist) and archived as `.migrated`.
- Daemon save interval raised from 0.5s to 5s, and SSID/signal/gateway lookups
  that spawn subprocesses are cached and refreshed every 5 seconds, keeping the
  daemon near-idle.

### Fixed
- Daemon crash (`KeyError: 'total_rx'`) when a config-created SSID (e.g. one
  added via `gateway trust`) received usage updates before any measurement
  existed. `update_usage()` now backfills the full default structure, and
  `get_usage_summary()` uses safe defaults for partial SSIDs.
- Stale alert settings in the running daemon: CLI `alert` changes are now merged
  into the daemon's runtime state instead of requiring a restart.
- Counter clobbering: a short-lived CLI save could roll back the daemon's fresher
  counters for other SSIDs. State blobs are now written only for SSIDs that were
  actually mutated (`_dirty_ssids`).
- Automatic cleanup ran every daemon tick because `last_cleanup` was only
  persisted when records were removed; it now saves even when nothing is cleaned.

## [0.1.3] - 2026-07-31

### Added
- Accurate per-app network tracking via a root conntrack collector (`perapp`
  subcommand). The collector runs as a systemd system service, parses
  `/proc/net/nf_conntrack`, and writes a cumulative per-app snapshot to
  `/run/wifi-tracker/per_app.json` (mode 0644) that the user daemon reads.
  High-usage alerts and `top-apps` now prefer this data.
- `perapp install` / `perapp remove` / `perapp status` commands. Install and
  remove auto-elevate via `sudo` with `PYTHONDONTWRITEBYTECODE=1`, so the tool's
  uv install directory never accumulates root-owned `__pycache__` files that
  would block `uv tool install`.

### Changed
- Per-app estimates from `/proc/pid/io` (the fallback path) are now scaled so
  their sum never exceeds the real interface delta. The old `rchar - read_bytes`
  approximation overcounted browser traffic (page cache, IPC) by ~30x, which
  produced false high-usage alerts (e.g. "Brave used 1GB in 1 minute").
- Daemon shutdown signals now set a flag that the main loop honors instead of
  calling cleanup/`sys.exit()` inside the signal handler, avoiding blocking I/O
  during logout/shutdown.
- User systemd service gains `TimeoutStopSec=10` and `KillMode=process`.
- CI updated to Node 24 based actions (`actions/checkout@v5`,
  `actions/setup-python@v6`), removing the Node 20 deprecation warning.
- Shell completions are now fully dynamic. The completion handlers in `cli.py`
  were refactored into a decorator-registered table (`_completer(...)`), and the
  fish completion script now delegates every suggestion to
  `wifi-tracker --complete ...` like bash/zsh already did — no more hardcoded
  `complete -c` lines that can drift out of date with the CLI.

### Fixed
- zsh completions returned columnar (space-padded) output that the completion
  script split on newlines, producing garbage suggestions. `--complete zsh` now
  emits one suggestion per line (like fish). Regression tests added in
  `tests/test_completions.py`.

### Added
- `tests/test_cli.py` (31 tests): `WiFiTracker` command handlers (limit,
  remove-limit, usage-from, cleanup, alert, stop, top-apps, perapp, networks)
  and `main()` subcommand dispatch incl. alias resolution.
- `tests/test_process_manager.py` (20 tests): PID file lifecycle, instance
  discovery, instance killing, systemd install/remove, process info, and top
  network apps.
- `tests/test_display_manager.py` (26 tests): byte/rate/duration formatting,
  period usage calculation, watch display, ASCII graph, quick status, and JSON
  output helpers.
- `tests/test_alert_manager.py` (28 tests): size/window parsing, limit
  thresholds (100%, 80%, reset), daily summary.
- `tests/test_notification_manager.py` (19 tests): notification sending,
  gateway trust and high-usage action prompts (notify-send.sh/zenity/fallback).
  Overall coverage improved from 58% to 68%.
- README testing section and project tree updated to reflect the full test
  suite; CONTRIBUTING now uses `uv run` for all dev commands.

## [0.1.2] - 2026-07-23

### Fixed
- `today` command now reports actual today consumption (midnight→now) instead of
  the last 24h rolling window, so the daily limit percentage is semantically correct
- `today` command now displays the mean transfer rate (daily total ÷ seconds elapsed)
  instead of the instantaneous rate (which was 0 when the daemon was not running)

## [0.1.1] - 2025-06-20

### Added
- High-usage app alerts with per-PID delta tracking via `/proc/pid/io`
- Interactive notify-send.sh/zenity dialogs for gateway trust/block and high-usage actions
- App safe list (`mark-safe`) and auto-kill list (`kill-app`) per SSID
- Gateway trust/untrust/block/unblock CLI commands
- `--json` flag for machine-readable output on `status` and `today`
- `--quiet` flag to suppress desktop notifications
- `--version` flag
- Shell completions for `--range`, `--from-date`, `--to-date`, SSID names, and app names
- Fish shell completions

### Fixed
- Gateway notification spam (deduplication per daemon session)
- Subprocess race condition in gateway trust/block commands
- Interface counter reset detection (large time gaps, sleep/resume)
- Gateway matching by IP only (ignore MAC changes)
- One-shot notification sending (no retry loops)

## [0.1.0] - 2025-06-16

### Added
- Real-time WiFi usage monitoring with live upload/download rates
- Daemon mode with double-fork daemonization and systemd support
- Watch mode with interactive Rich terminal dashboard
- Data limits (daily/weekly/monthly) per SSID with 80%/100% threshold warnings
- High-usage alerts with configurable bandwidth threshold and time window
- Top network apps detection via `/proc/pid/io`
- MITM/rogue gateway detection with OUI vendor lookup
- ASCII usage graph with multi-range support (1h, 24h, 7d, 30d, 12m)
- Per-minute usage tracking for 1h graph granularity
- Desktop notifications via `notify-send`, `notify-send.sh`, or `zenity`
- Interactive gateway trust/block prompts
- App safe list and auto-kill list per SSID
- Shell completions for bash, zsh, and fish
- XDG Base Directory compliance for all data paths
- Automatic data cleanup (90 days)
- Legacy data migration from `~/.cache/` to XDG locations
- Data backup on save (`.json.bak`)
- `install.sh` script for easy installation with completions
- GitHub Actions CI (lint, format check, test, build)
