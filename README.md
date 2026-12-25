# WiFi Tracker

[![CI](https://github.com/BeshoyEhab/wifi-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/BeshoyEhab/wifi-tracker/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/BeshoyEhab/wifi-tracker/blob/master/LICENSE.md)

Monitor WiFi usage with live rates, data caps, per-app tracking, rogue gateway detection, and daemon mode.

![Demo](https://raw.githubusercontent.com/BeshoyEhab/wifi-tracker/master/demo.gif)

## Features

- **Live monitoring** — real-time download/upload rates, session totals, lifetime stats
- **Daemon mode** — background collection with double-fork, PID file, and systemd support
- **Interactive dashboard** — Rich-powered `watch` mode with live-updating panels
- **Data limits** — daily, weekly, or monthly caps per SSID with 80%/100% desktop alerts
- **Quota forecast** — track a renewable, shared quota: what is left, when it runs out, how much to use per day
- **High-usage alerts** — configurable threshold + time window (e.g. 2 GB in 1 hour)
- **Accurate per-app tracking** — root conntrack collector (`perapp`) reads `/proc/net/nf_conntrack` for precise per-process traffic; `/proc/pid/io` fallback is scaled to the real interface delta so browser estimates never overcount
- **Unknown gateway detection** — prompts to trust or block a gateway IP not seen before on a network, with OUI vendor lookup
- **Historical graphs** — ASCII bar charts for any range, from `30m` to `12M`
- **One-line status** — `today` shows today's consumption (midnight→now) with mean rate and daily limit %
- **Desktop notifications** — `notify-send`, `notify-send.sh` (interactive buttons), or `zenity` dialogs
- **Shell completions** — bash, zsh, fish (commands, flags, SSIDs, app names)
- **JSON and CSV output** — `--json` on every command except `daemon` and `watch`; `export` for CSV
- **Systemd integration** — one-command install/remove as a user service
- **XDG compliant** — respects `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `XDG_CONFIG_HOME`, `XDG_RUNTIME_DIR`
- **Permanent daily history** — daily totals are kept; hourly, per-minute and per-app detail is purged after 90 days; incremental SQLite writes keep save cost constant as history grows

## Documentation

- [Quota guide](https://github.com/BeshoyEhab/wifi-tracker/blob/master/docs/QUOTA.md) — renewable and shared plans, forecasts, alerts
- [Troubleshooting](https://github.com/BeshoyEhab/wifi-tracker/blob/master/docs/TROUBLESHOOTING.md) — upgrading, backups, common questions
- [Changelog](https://github.com/BeshoyEhab/wifi-tracker/blob/master/CHANGELOG.md) · [Roadmap](https://github.com/BeshoyEhab/wifi-tracker/blob/master/ROADMAP.md) · [Contributing](https://github.com/BeshoyEhab/wifi-tracker/blob/master/CONTRIBUTING.md) · [Security](https://github.com/BeshoyEhab/wifi-tracker/blob/master/SECURITY.md)

## Installation

The package is called `wifi-usage-tracker` on PyPI; the command is `wifi-tracker`.

### uv or pipx (recommended)

```bash
uv tool install wifi-usage-tracker
# or
pipx install wifi-usage-tracker
```

Upgrade: `uv tool upgrade wifi-usage-tracker` or `pipx upgrade wifi-usage-tracker`
Uninstall: `uv tool uninstall wifi-usage-tracker` or `pipx uninstall wifi-usage-tracker`

Installed 0.3.0 or older? Uninstall `wifi-tracker` first; your data is kept.

### install.sh (with shell completions)

```bash
git clone https://github.com/BeshoyEhab/wifi-tracker.git
cd wifi-tracker
./install.sh
```

Auto-detects `uv`, `pipx`, or `pip` and sets up bash/zsh/fish completions.

### From a checkout (manual)

```bash
uv tool install .
# or
pip install --user .
```

## Quick Start

```bash
# Start monitoring in background
wifi-tracker daemon

# Quick check
wifi-tracker today

# Interactive dashboard
wifi-tracker watch

# Set a daily data cap
wifi-tracker limit HomeWiFi 2GB daily

# Or track a plan you renew yourself, and see when it runs out
wifi-tracker renew HomeWiFi 140GB
wifi-tracker remaining HomeWiFi 85GB   # what your provider shows
wifi-tracker quota

# Configure high-usage alert
wifi-tracker alert 500MB 1h

# Install accurate per-app collector (root conntrack service, prompts for sudo)
wifi-tracker perapp install

# Show usage graph
wifi-tracker graph

# View top apps (uses collector data when available)
wifi-tracker top-apps

# Stop the daemon
wifi-tracker stop
```

## Command Reference

Global options:

| Flag | Description |
|------|-------------|
| `--interface`, `-i` | Network interface (auto-detected) |
| `--interval` | Polling interval in seconds (default 0.5) |
| `--quiet`, `-q` | Suppress desktop notifications |
| `--json`, `-j` | Machine-readable JSON output |
| `--version` | Show version and exit |

### Monitoring

| Command | Aliases | Description |
|---------|---------|-------------|
| `daemon` | `d` | Start background monitoring (double-fork, PID file, signal handlers) |
| `watch` | `w` | Live Rich TUI dashboard (rates, session, limits, graphing) |
| `status` | `s` | Usage statistics table with limit percentage per SSID |
| `today` | `t` | Quick one-line status: today's use (midnight→now), mean rate, daily limit %, top app |
| `graph` | `g` | ASCII bar graph for any SSID at `1h` (per-minute), `24h`, or arbitrary `Nm`/`Nh`/`Nd`/`Nw`/`NM` |
| `top-apps [APP] [--days N]` | — | Apps ranked by traffic; name an `APP` for its command breakdown, or use `--days` for past days (both need the per-app collector) |
| `networks` | — | List all known SSIDs with gateway IP, total usage, last seen |

**`--range`** accepts arbitrary durations: `Nm` (minutes), `Nh` (hours), `Nd` (days), `Nw` (weeks), `NM` (months — note uppercase for months) — e.g. `30m`, `14h`, `14d`, `2w`, `3M`.

**`status` flags:** `--all`, `--from-date YYYY-MM-DD`, `--to-date YYYY-MM-DD`, `--range` (e.g. `--range 14d`)

**`graph` flags:** `--range` (e.g. `14d`, `2w`), optional `SSID` argument

**`today` flags:** `--range` (arbitrary `Nm`/`Nh`/`Nd`/`Nw`/`NM`; `today` reports the window's usage)

#### Aliases

```
daemon → d
watch  → w
status → s
today  → t
graph  → g
```

### Limits & Alerts

| Command | Description |
|---------|-------------|
| `limit SSID SIZE INTERVAL` | Set data cap (e.g. `5GB monthly`, `500MB daily`, `1TB weekly`) |
| `remove-limit SSID` | Remove cap for a network |
| `usage-from SSID DATE` | Start counting usage from a date (`YYYY-MM-DD` or relative: `2weeks`, `1month`, `14days`) |
| `alert show` | Display current alert threshold and window |
| `alert THRESHOLD WINDOW` | Set high-usage alert (e.g. `2GB 1h`, `500M 30m`, `5G 2d`) |

### Quota

For plans with a fixed amount of data that you renew yourself, possibly shared
with other devices.

| Command | Description |
|---------|-------------|
| `renew SSID [SIZE] [--days N] [--date WHEN]` | Start a new cycle now, or at a past `WHEN` (`YYYY-MM-DD` or `'YYYY-MM-DD HH:MM'`). Size and days default to the last cycle's; repeating it within an hour corrects the cycle |
| `remaining SSID SIZE` | Enter the remaining quota your provider shows |
| `quota [SSID] [--history]` | What is left, daily rates, run-out range and daily budget; or past cycles |

The tracker only sees this machine. Each `remaining` reading shows what the whole
home used since the last one; subtracting this machine's traffic gives the other
devices' daily rate. One or two readings a week are enough. This machine's own
usage is forecast by whichever of three small models best predicts your history.

See the [quota guide](https://github.com/BeshoyEhab/wifi-tracker/blob/master/docs/QUOTA.md) for setup, examples and how it works.

### Security

| Command | Description |
|---------|-------------|
| `trust-gateway SSID IP [--mac MAC]` | Mark a gateway as safe |
| `trusted-gateways [SSID]` | List trusted gateways |
| `untrust-gateway SSID IP` | Remove a trusted gateway |
| `block-gateway SSID IP [--mac MAC]` | Suppress notifications for a gateway |
| `blocked-gateways [SSID]` | List blocked gateways |
| `unblock-gateway SSID IP` | Remove a blocked gateway |
| `mark-safe SSID APP [--always]` | Suppress alerts/kills for an app (once or permanently) |
| `safe-apps [SSID]` | List apps marked safe |
| `kill-app SSID APP [--always]` | Kill an app immediately; with `--always`, also auto-kill it whenever the SSID's data limit or quota is used up |
| `kill-list [SSID]` | List apps set for auto-kill |

### Management

| Command | Description |
|---------|-------------|
| `stop` | Gracefully stop the daemon (SIGTERM + force-kill stragglers) |
| `cleanup [DAYS] [--all]` | Purge hourly, per-minute and per-app detail older than N days (default: 90); `--all` also deletes daily totals |
| `export {daily,monthly,cycles} [SSID] [--output FILE]` | Export totals as CSV |
| `backup` | Create a timestamped SQLite backup (`wifi_usage-*.bak`) via the sqlite3 backup API |
| `install-service` | Install user systemd unit (`~/.config/systemd/user/wifi-tracker.service`) |
| `remove-service` | Stop, disable, and remove the systemd unit |
| `perapp install [--interface IFACE]` | Install root conntrack collector systemd service (auto-elevates via sudo) |
| `perapp remove` | Stop and remove the root collector service |
| `perapp status` | Show collector install state, service status, last snapshot, tracked apps |

## Architecture

```
wifi_tracker_modules/
├── __init__.py              # Package init, version, re-exports
├── cli.py                   # Argument parsing, WiFiTracker orchestrator
├── config.py                # XDG paths, app-wide constants
├── data_manager.py          # SQLite persistence, daily/hourly/minutely tracking, limits
├── network_monitor.py       # Interface stats, SSID, gateway IP/MAC, rates
├── process_manager.py       # Daemonization, PID, systemd, top-apps via /proc
├── display_manager.py       # Rich TUI, ASCII graph, one-line status, JSON formatters
├── alert_manager.py         # Limit checks, high-usage alerts, daily summaries
├── notification_manager.py  # Desktop notifications + interactive dialogs
├── quota.py                 # Renewal cycles, provider readings, quota alerts
├── forecast.py              # Small self-selecting usage models
├── app_manager.py           # New-app detection, high-usage app alerts
├── perapp.py                # Root collector reader + service management (perapp subcommand)
└── perapp_collector.py      # Root conntrack collector (systemd system service)
```

### Module Details

**`cli.py`** — `WiFiTracker` class orchestrates all modes. Parses subcommands via `argparse`, resolves aliases, creates module instances, dispatches to mode handlers (`daemon_mode`, `watch_mode`, `status_mode`, etc.). Shell completion engine in `_handle_completion`, backed by a decorator-registered handler table (`_COMPLETERS`).

**`config.py`** — `Config` class with static methods for XDG-compliant paths:
- `get_data_file()` → `~/.local/share/wifi-tracker/wifi_usage.json` (legacy; the live `.db` path is derived from it)
- `get_limits_file()` → `~/.local/share/wifi-tracker/wifi_limits.json` (legacy, imported once)
- `get_pid_file()` → `$XDG_RUNTIME_DIR/wifi-tracker/daemon.pid`
- `get_log_file()` → `~/.cache/wifi-tracker/daemon.log`
- `get_error_log_file()` → `~/.cache/wifi-tracker/error.log`

Constants: `SAVE_INTERVAL=5`, `CLEANUP_DAYS=90`, `MINUTELY_MAX_ENTRIES=1440`, `NEW_APP_THRESHOLD=5`, `NEW_APP_CHECK_INTERVAL=30`, `APP_LOAD_DAYS=7`.

**`data_manager.py`** — `DataManager` persistence backed by SQLite (stdlib `sqlite3`, WAL mode):
- Incremental writes: only per-SSID state blobs that actually changed, buckets mutated since the last save, and new app-usage entries are written — history is never rewritten, so save cost stays constant as data grows. A short-lived CLI process only writes SSIDs it edited, so it can never roll back the daemon's fresher counters
- Historical app-usage ranges are queried straight from the DB (`get_app_usage_range()`), and only a rolling window (`APP_LOAD_DAYS`) is held in memory
- Cross-process merge: CLI edits to gateways/app lists/alert settings are merged into the daemon's save so no process's edits vanish. Limits are always edited by re-reading them inside the write transaction, and the daemon calls `refresh_limits()` every 5 seconds
- `cleanup_old_data()` removes hourly/per-minute detail and per-app rows but keeps daily totals unless `include_daily` is set
- One-time migration imports legacy `wifi_usage.json`/`wifi_limits.json` into `wifi_usage.db` and archives them as `.migrated`
- Per-SSID tracking of `total_rx/tx`, `daily` dict (keyed by `YYYY-MM-DD`), `hourly`, `minutely`, sessions, peaks; limits stored in the DB
- `compute_app_scale_factors()` / `record_app_deltas()` — per-app accounting (scaled `/proc/pid/io` estimates plus deltas from the root conntrack collector)

**`network_monitor.py`** — `NetworkMonitor` reads interface stats from `/proc/net/dev`, detects SSID via `iwgetid`/`iwconfig`/`nmcli`, calculates rates from deltas, parses signal quality from `iwconfig`, reads gateway IP from `/proc/net/route` (or `ip route`), looks up MAC via `/proc/net/arp` (with ping fallback to populate the table), and maps OUI prefixes to vendor names.

**`process_manager.py`** — `ProcessManager` handles:
- Daemonization: double-fork, `setsid`, `umask`, stdin/stdout/stderr redirect to `/dev/null`
- Instance management: `find_all_instances`, `kill_all_instances` (SIGTERM → wait → SIGKILL)
- PID file: create, remove, staleness check
- systemd: install/remove user service
- Top apps: iterates `psutil.net_connections("inet")`, reads `/proc/pid/io` for `rchar/wchar` minus `read_bytes/write_bytes` as network-IO approximation (heuristic fallback when the conntrack collector is unavailable)
- Signal handlers: SIGTERM, SIGINT, SIGHUP, SIGUSR1 set a shutdown flag that the main loop honors (no blocking I/O in signal context)
- Logging: `_log_info` / `_log_error` to `daemon.log` / `error.log`

**`display_manager.py`** — `DisplayManager` provides:
- `create_layout()` — Rich `Layout` with header, stats table, live-speed panel, data-limit progress bar
- `build_watch_display()` — plain-text fallback when Rich is unavailable
- `print_detailed_stats()` — Rich `Table` of all SSIDs with total/period/connections/limit
- `print_quick_status()` — one-line `today` output
- `print_ascii_graph()` — Unicode bar chart (█░) with auto-scaled bars
- `format_bytes()` / `format_rate()` / `format_duration()` — human-readable formatting
- `output_json()` / `format_status_json()` / `format_stats_json()` — JSON serialization
- `_calculate_period_usage()` — sums daily records for any interval or date range

**`alert_manager.py`** — `AlertManager` checks limits (80%/100% thresholds, counted from `usage-from` when set), sends daily summary notifications, and provides static parsers (`parse_size`, `parse_window`, `format_window`).

**`notification_manager.py`** — `NotificationManager` wraps `notify-send` (plain notifications), `notify-send.sh` (interactive trust/block buttons), and `zenity` (fallback GUI dialogs). Priority: `notify-send.sh` > `zenity` > plain notification. Holds a global singleton `notifier`. The gateway prompt runs in a background thread; the monitoring loop applies the answer, because it owns the SQLite connection.

**`app_manager.py`** — `AppManager` tracks new apps (first network access alerts after a 5-app threshold) and checks high-usage apps against the configured alert threshold, respecting the safe list and re-arming once an app falls below the threshold. `enforce_kill_list()` kills apps listed with `kill-app --always` when the limit or quota is used up. It prefers accurate per-app data from the root conntrack collector (`_record_from_collector`) and falls back to the scaled `/proc/pid/io` heuristic.

**`quota.py`** — `QuotaManager` stores renewal cycles and provider readings. A cycle records the network's lifetime byte total at its start, so usage since a renewal is exact to the moment. It learns other devices' daily rate, estimates what is left and when it runs out (`status()`), and sends quota alerts. `exhausted()`, used for auto-kill, ignores estimates.

**`forecast.py`** — pure functions, stdlib only: three daily-usage models, `backtest()` and `choose_model()`. `QuotaManager` re-evaluates the choice weekly and stores it under `quota_models` in `meta`.

**`perapp.py`** — reader + service manager for the accurate per-app collector. `read_snapshot()` loads the fresh cumulative snapshot from `/run/wifi-tracker/per_app.json`; `install_system_service()`/`remove_system_service()` manage the systemd system unit and enable `nf_conntrack_acct`. `install`/`remove` auto-elevate via `sudo` with `PYTHONDONTWRITEBYTECODE=1` so the tool's own uv install dir never accumulates root-owned `__pycache__` files.

**`perapp_collector.py`** — stdlib-only root service that parses `/proc/net/nf_conntrack`, maps flows to PIDs via local sockets, and atomically writes cumulative per-app byte counts to `/run/wifi-tracker/per_app.json` (mode 0644), plus daily totals to `/var/lib/wifi-tracker/per_app_history.json`. Connections already open when it starts only set a baseline; later ones count from their first byte. Gracefully degrades when run without root (used for local testing).

## Data Flow

```
iwgetid/iwconfig/nmcli         /proc/net/dev
      │                             │
      ▼                             ▼
 NetworkMonitor ──► SSID ──┐  Interface Stats ──┐
                           │                    │
                           ▼                    ▼
                     DataManager.update_usage()
                           │
                    ┌──────┴──────┐
                    ▼              ▼
              wifi_usage.db    Limits checks
              (SQLite: daily/  (AlertManager,
               hourly/minute-   QuotaManager)
               ly, per-app)        ▼
                              Notifications
                              (notify-send/
                               notify-send.sh/
                               zenity)
```

In daemon mode, measurements are collected every `interval` seconds (default 0.5). Deltas are accumulated into daily/hourly/minutely buckets. Per-app data is sampled every 60 seconds via `AppManager.check_high_usage_apps()` — it prefers the root conntrack collector snapshot (when installed and fresh) and otherwise falls back to `/proc/pid/io` estimates scaled to the real interface delta. Data is flushed to disk every `SAVE_INTERVAL` seconds (5s, so the daemon stays near-idle), and SSID/signal/gateway lookups that spawn subprocesses are cached and refreshed every 5 seconds. Limits are refreshed and the kill list enforced at each flush; quota alerts are checked every 60 seconds. If measurements are more than 5 seconds apart (sleep, daemon restart), the traffic in between is not counted.

## Data Storage

All paths respect `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `XDG_CONFIG_HOME`, and `XDG_RUNTIME_DIR`.

| File | Default Path | Contents |
|------|-------------|----------|
| Database | `~/.local/share/wifi-tracker/wifi_usage.db` | SQLite store: per-SSID state, daily/hourly/minutely history, app usage, gateways, safe/kill lists, limits, quota cycles and readings, metadata (WAL mode) |
| Archived JSON | `~/.local/share/wifi-tracker/wifi_usage.json.migrated` | Pre-migration JSON (kept as a one-time backup) |
| Backup | `~/.local/share/wifi-tracker/wifi_usage-<timestamp>.bak` | Consistent SQLite snapshot from `wifi-tracker backup` |
| Daemon log | `~/.cache/wifi-tracker/daemon.log` | INFO-level daemon messages |
| Error log | `~/.cache/wifi-tracker/error.log` | ERROR-level messages (monitoring loop, file I/O, etc.) |
| PID file | `$XDG_RUNTIME_DIR/wifi-tracker/daemon.pid` | Daemon process ID for `stop` and staleness checks |
| Per-app snapshot | `/run/wifi-tracker/per_app.json` | Cumulative per-app byte counts written by the root conntrack collector (mode 0644) |
| Per-app history | `/var/lib/wifi-tracker/per_app_history.json` | Per-day per-app totals from the collector, kept for 90 days |

### Database Schema

```sql
ssids(ssid TEXT PRIMARY KEY, state TEXT)          -- per-SSID totals, lists, counters (JSON)
daily(ssid, date, rx, tx, sessions, ...)          -- per-day rollups, PK (ssid, date)
hourly(ssid, date, hour, total)                   -- per-hour graph buckets
minutely(ssid, date, minute, total)               -- per-minute graph buckets
app_usage(ssid, app, ts, sent, recv)              -- per-app deltas (indexed on ssid + ts)
meta(key TEXT PRIMARY KEY, value TEXT)            -- metadata, alert settings, limits
quota_cycles(id, ssid, started_at, quota, ...)    -- one row per renewal
quota_readings(cycle_id, ts, remaining, ...)      -- provider readings
```

Writes are incremental: only mutated buckets and new app-usage entries are persisted each `SAVE_INTERVAL`, so save cost is independent of data size.

### Legacy JSON Structure (pre-migration, abbreviated)

This is the structure the one-time migration imports from; the live store is the SQLite database above.

```json
{
  "HomeWiFi": {
    "total_rx": 150000000000,
    "total_tx": 48000000000,
    "first_seen": "2026-01-15T08:30:00",
    "last_seen": "2026-07-23T13:52:00",
    "connection_count": 847,
    "daily": {
      "2026-07-23": {
        "rx": 5000000000,
        "tx": 2000000000,
        "hourly": { "09": 350000000, "10": 420000000 },
        "minutely": { "09:00": 15000000, "09:01": 12000000 },
        "peak_rx_rate": 125000000,
        "data_points": 7200
      }
    },
    "known_gateways": [{ "ip": "192.168.1.1", "mac": "A4:2B:8C:...", "vendor": "Netgear" }],
    "safe_apps": ["firefox"],
    "app_usage": {
      "firefox": {
        "entries": [{ "ts": "2026-07-23T13:00:00", "sent": 1024, "recv": 4096 }]
      }
    }
  },
  "_metadata": {
    "last_cleanup": "2026-07-22T13:00:00",
    "alert_settings": { "threshold_bytes": 5368709120, "window_hours": 1 }
  }
}
```

## Security Features

### Unknown Gateway Detection

When the daemon detects a gateway IP that hasn't been seen before on an SSID:

1. If the gateway is in the **trusted** list — silent pass
2. If the gateway is in the **blocked** list — silent pass (notifications suppressed)
3. Otherwise — interactive prompt via `notify-send.sh` (buttons: Trust / Block) or `zenity` (radio list), with a 60-second timeout. Monitoring continues while it waits. If no interactive tool is available, a plain notification is sent with the CLI trust command.

The gateway is identified by **IP** (not MAC), since MACs can change due to ISP equipment swaps. This notices an unfamiliar network setup, but **not** an attacker who reuses your router's IP address. Don't rely on it as protection against man-in-the-middle attacks.

### App Safe / Kill Lists

- `mark-safe --always` — permanently suppress alerts and auto-kill for an app on a given SSID
- `mark-safe` (without `--always`) — one-time pass (used up by the next alert it suppresses)
- `kill-app --always` — kill now, and have the daemon kill it whenever the data limit or quota is used up on that SSID (a force-kill: unsaved work is lost; apps marked safe are never killed)
- `kill-app` (without `--always`) — kill now only

## Shell Completions

Three completion files are provided in `completions/`:

- `completions/wifi-tracker.bash` — bash
- `completions/_wifi-tracker` — zsh
- `completions/wifi-tracker.fish` — fish

The `install.sh` script copies them to the standard locations automatically.
All three are **fully dynamic**: every command, flag, and argument suggestion is generated live by the CLI's embedded completion engine (`wifi-tracker --complete <shell> ...`), so completions never go stale when new commands or flags are added. This includes SSID names, running app names, data-limit sizes, cleanup day counts, export types, and `perapp` subcommands.

## Desktop Notifications

| Tool | Purpose | Required? |
|------|---------|-----------|
| `notify-send` | Plain notifications (limit, quota and app warnings, connection changes, daily summary) | Optional (no notifications without it) |
| `notify-send.sh` | Interactive action buttons for gateway trust/block | Optional (falls back to zenity or plain notification) |
| `zenity` | GUI radio-list dialog for interactive prompts | Optional (falls back to plain notification) |

Priority: `notify-send.sh` > `zenity` > `notify-send` (plain).

Use `--quiet` / `-q` to suppress all notifications.

## Requirements

### Python

- Python 3.12+
- Linux (reads `/proc/net/dev`, `/proc/net/route`, `/proc/net/arp`, `/proc/pid/io`)
- `psutil` (≥7.2.2) — process iteration, network connections, PID management
- `rich` (≥14.3.2) — terminal dashboard, tables, panels (optional, degrades gracefully)

### System Tools

| Tool | Purpose | Required? |
|------|---------|-----------|
| `iwconfig` | Wireless interface detection, signal quality | Yes |
| `iwgetid` | SSID detection | Yes |
| `nmcli` | SSID fallback when `iwgetid` fails | Optional |
| `ip` | Gateway IP detection fallback | Optional |
| `ping` | ARP table population for gateway MAC lookup | Optional |
| `notify-send` | Desktop notifications | Optional |
| `notify-send.sh` | Interactive action buttons in notifications | Optional |
| `zenity` | Alternative interactive dialogs | Optional |
| `systemctl` | Systemd service management | For `install-service` / `perapp` |
| `conntrack` / `nf_conntrack` | Per-app network accounting (`/proc/net/nf_conntrack`) | For `perapp install` (root, enables `nf_conntrack_acct`) |

## Project Structure

```
wifi-tracker/
├── wifi_tracker_modules/
│   ├── __init__.py
│   ├── cli.py
│   ├── config.py
│   ├── data_manager.py
│   ├── network_monitor.py
│   ├── process_manager.py
│   ├── display_manager.py
│   ├── alert_manager.py
│   ├── notification_manager.py
│   ├── app_manager.py
│   ├── quota.py
│   ├── forecast.py
│   ├── perapp.py
│   └── perapp_collector.py
├── completions/
│   ├── wifi-tracker.bash
│   ├── _wifi-tracker
│   └── wifi-tracker.fish
├── demo/record.sh           # records demo.gif with made-up data
├── docs/
│   ├── QUOTA.md
│   ├── TROUBLESHOOTING.md
│   └── superpowers/          # design notes and plans
├── tests/
│   ├── __init__.py
│   ├── conftest.py
│   ├── test_accuracy_fixes.py
│   ├── test_alert_manager.py
│   ├── test_cli.py
│   ├── test_completions.py
│   ├── test_data_manager.py
│   ├── test_display_manager.py
│   ├── test_network_monitor.py
│   ├── test_notification_manager.py
│   ├── test_perapp.py
│   ├── test_process_manager.py
│   └── test_quota.py
├── .github/workflows/ci.yml
├── .pre-commit-config.yaml
├── .editorconfig
├── install.sh
├── pyproject.toml
├── uv.lock
├── demo.gif
├── CHANGELOG.md
├── CONTRIBUTING.md
├── ROADMAP.md
├── SECURITY.md
└── LICENSE.md
```

## Testing

```bash
# Run all tests
uv run --with pytest pytest

# With coverage
uv run --with pytest,pytest-cov pytest --cov=wifi_tracker_modules
```

Current test coverage (~68%): `DataManager` (storage CRUD, limits, gateways, app
lists, app scaling), `NetworkMonitor` (interface detection, SSID, rates, gateway
lookup), `perapp`/`perapp_collector` (snapshot parsing, conntrack parsing, service
management), `cli.py` (command handlers + subcommand dispatch + completion engine),
`process_manager` (PID lifecycle, instance discovery/killing, systemd service),
`display_manager` (formatting, graphs, JSON), `alert_manager` (limit thresholds,
size/window parsing), `notification_manager` (sending, interactive prompts), and `quota`/`forecast` (cycles,
learning from readings, forecasts, alerts, export). Tests use temporary databases and
never touch your real data.

## Contributing

See [CONTRIBUTING.md](https://github.com/BeshoyEhab/wifi-tracker/blob/master/CONTRIBUTING.md) for development setup, linting, and PR guidelines.

## License

[MIT](https://github.com/BeshoyEhab/wifi-tracker/blob/master/LICENSE.md) — Copyright (c) 2025 Bishoy Ehab
