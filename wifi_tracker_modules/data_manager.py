"""
Data Manager Module for WiFi Tracker
Handles data persistence, validation, and management
"""

import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import Config

_RANGE_RE = re.compile(r"^(\d+)\s*([hdwmM])$")


def parse_range(range_str: str) -> tuple[str, int] | None:
    """Parse a --range string like '45m', '14h', '7d', '2w', '3M'.

    Returns (unit, count) with unit in {'h', 'd', 'w', 'm', 'M'} where 'm' is
    minutes and 'M' is months (the standard lowercase-minute / uppercase-month
    distinction). Returns None if the string is not a valid range.
    """
    if not range_str:
        return None
    match = _RANGE_RE.match(range_str.strip())
    if not match:
        return None
    return match.group(2), int(match.group(1))


class DataManager:
    """
    Manages WiFi usage data persistence and validation.

    Attributes:
        data_file (Path): Legacy JSON usage-data path (migration source).
        limits_file (Path): Legacy JSON limits path (migration source).
        db_file (Path): SQLite database path used for actual storage.
        usage_data (Dict): In-memory storage of usage data.
        limits_data (Dict): In-memory storage of limits data.
    """

    def __init__(self, data_file: str | None = None, limits_file: str | None = None):
        """
        Initialize the Data Manager.

        Storage is SQLite-backed. The legacy JSON file (``data_file``) is kept
        as a migration source: the first run with real data imports it into the
        database and renames it to ``.migrated``.

        Args:
            data_file (str, optional): Legacy JSON usage-data path (derives the
                ``.db`` path used for actual storage).
            limits_file (str, optional): Legacy JSON limits path (migrated once).
        """
        self.data_file = Path(data_file) if data_file else Config.get_data_file()
        self.limits_file = Path(limits_file) if limits_file else Config.get_limits_file()
        self.db_file = self.data_file.with_suffix(".db")

        # Check for legacy data and migrate if needed
        self._check_and_migrate_legacy_data()

        # Initialize data structures
        self.usage_data: dict[str, Any] = {}
        self.limits_data: dict[str, Any] = {}
        self._metadata: dict[str, Any] = {}  # Track cleanup and other metadata
        # Config fields edited by this process; preserved during save_data's
        # cross-process merge (the in-memory value wins for these).
        self._dirty_config: set[tuple[str, str]] = set()
        self._alert_settings: dict[str, Any] = {
            "threshold_bytes": 5 * 1024**3,  # 5GB default
            "window_hours": 1,  # 1 hour default
        }
        # (ssid, date) buckets mutated in memory but not yet persisted.
        self._dirty_days: set[tuple[str, str]] = set()
        # SSIDs whose state blob changed in memory; only these are rewritten on
        # save so a short-lived CLI process can't clobber the daemon's counters
        # for SSIDs it never touched.
        self._dirty_ssids: set[str] = set()
        # Per (ssid, app): how many in-memory app_usage entries are already in
        # the database. Only the tail beyond this watermark is inserted on save.
        self._synced: dict[tuple[str, str], int] = {}

        self._init_db()
        self._migrate_from_json_if_needed()

        # Load existing data
        self.load_data()
        self.load_limits()
        self._load_alert_settings()

    # Config-style per-SSID fields the CLI edits while the daemon keeps running.
    # Merged from the on-disk copy at save time so no process's edits vanish.
    _CONFIG_KEYS = (
        "known_gateways",
        "blocked_gateways",
        "safe_apps",
        "safe_apps_onetime",
        "kill_apps",
        "kill_apps_onetime",
    )

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS ssids (
        ssid TEXT PRIMARY KEY,
        state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS daily (
        ssid TEXT NOT NULL,
        date TEXT NOT NULL,
        rx INTEGER NOT NULL DEFAULT 0,
        tx INTEGER NOT NULL DEFAULT 0,
        sessions INTEGER NOT NULL DEFAULT 0,
        first_connection TEXT,
        last_connection TEXT,
        peak_rx_rate REAL NOT NULL DEFAULT 0,
        peak_tx_rate REAL NOT NULL DEFAULT 0,
        connection_duration INTEGER NOT NULL DEFAULT 0,
        data_points INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (ssid, date)
    );
    CREATE TABLE IF NOT EXISTS hourly (
        ssid TEXT NOT NULL,
        date TEXT NOT NULL,
        hour TEXT NOT NULL,
        total INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (ssid, date, hour)
    );
    CREATE TABLE IF NOT EXISTS minutely (
        ssid TEXT NOT NULL,
        date TEXT NOT NULL,
        minute TEXT NOT NULL,
        total INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (ssid, date, minute)
    );
    CREATE TABLE IF NOT EXISTS app_usage (
        ssid TEXT NOT NULL,
        app TEXT NOT NULL,
        ts TEXT NOT NULL,
        sent INTEGER NOT NULL DEFAULT 0,
        recv INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_app_usage_ssid_ts ON app_usage(ssid, ts);
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS quota_cycles (
        id INTEGER PRIMARY KEY,
        ssid TEXT NOT NULL,
        started_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        quota INTEGER NOT NULL,
        plan_days INTEGER NOT NULL,
        start_total INTEGER NOT NULL,
        ended_at TEXT,
        laptop_used INTEGER,
        home_used INTEGER,
        alerts TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS quota_readings (
        cycle_id INTEGER NOT NULL,
        ts TEXT NOT NULL,
        remaining INTEGER NOT NULL,
        laptop_total INTEGER NOT NULL
    );
    """

    def _init_db(self) -> None:
        """Open the SQLite database and ensure the schema exists."""
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        # autocommit mode: no implicit transactions, so DML scattered across the
        # codebase never leaks an open transaction. Multi-statement writes use
        # explicit BEGIN IMMEDIATE/COMMIT via _write_transaction.
        self._conn = sqlite3.connect(str(self.db_file), timeout=10.0, autocommit=True)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(self._SCHEMA)

    @contextlib.contextmanager
    def _write_transaction(self):
        """Run a block inside one SQLite write transaction (commit or rollback).

        Uses explicit BEGIN IMMEDIATE / COMMIT SQL because the connection is in
        autocommit mode where Connection.commit() is a no-op.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise

    def _migrate_from_json_if_needed(self) -> None:
        """Import legacy JSON data into SQLite once, then archive the JSON."""
        migrated = self._conn.execute("SELECT 1 FROM meta WHERE key='migrated'").fetchone()
        if migrated or not (self.data_file.exists() or self.limits_file.exists()):
            return

        metadata: dict[str, Any] = {}
        raw: dict[str, Any] | None = None
        if self.data_file.exists():
            try:
                raw = json.loads(self.data_file.read_text())
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                raw_metadata = raw.pop("_metadata", {})
                if isinstance(raw_metadata, dict):
                    metadata = raw_metadata

        try:
            limits = json.loads(self.limits_file.read_text())
        except (OSError, ValueError):
            limits = {}
        if not isinstance(limits, dict):
            limits = {}

        if not isinstance(raw, dict) or not raw:
            # Empty placeholder (or unreadable) — import just the limits and any
            # metadata (e.g. alert settings), then mark migrated. The empty files
            # are deliberately left in place: the 'migrated' flag stops re-import,
            # and archiving them here would make the next run's
            # _check_and_migrate_legacy_data re-trigger (data_file would be gone).
            with self._write_transaction():
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('limits', ?)",
                    (json.dumps(limits),),
                )
                if metadata:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES('_metadata', ?)",
                        (json.dumps(metadata),),
                    )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('migrated', '1')"
                )
            return

        print("🗄️  Migrating wifi_usage.json → wifi_usage.db ...", file=sys.stderr)

        with self._write_transaction():
            for ssid, ssid_data in raw.items():
                if not isinstance(ssid_data, dict):
                    continue
                state = {k: v for k, v in ssid_data.items() if k not in ("daily", "app_usage")}
                app_usage = ssid_data.get("app_usage", {})
                if not isinstance(app_usage, dict):
                    app_usage = {}
                app_pids = {
                    name: data.get("pids", {})
                    for name, data in app_usage.items()
                    if isinstance(data, dict) and data.get("pids")
                }
                state["app_pids"] = app_pids
                self._conn.execute(
                    "INSERT INTO ssids(ssid, state) VALUES(?, ?)", (ssid, json.dumps(state))
                )

                daily = ssid_data.get("daily", {})
                if not isinstance(daily, dict):
                    daily = {}
                for date, day in daily.items():
                    if not isinstance(day, dict):
                        continue
                    self._conn.execute(
                        "INSERT INTO daily(ssid, date, rx, tx, sessions, first_connection, "
                        "last_connection, peak_rx_rate, peak_tx_rate, connection_duration, "
                        "data_points) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            ssid,
                            date,
                            day.get("rx", 0),
                            day.get("tx", 0),
                            day.get("sessions", 0),
                            day.get("first_connection"),
                            day.get("last_connection"),
                            day.get("peak_rx_rate", 0),
                            day.get("peak_tx_rate", 0),
                            day.get("connection_duration", 0),
                            day.get("data_points", 0),
                        ),
                    )
                    for hour, total in (day.get("hourly") or {}).items():
                        self._conn.execute(
                            "INSERT INTO hourly(ssid, date, hour, total) VALUES(?,?,?,?)",
                            (ssid, date, hour, total),
                        )
                    for minute, total in (day.get("minutely") or {}).items():
                        self._conn.execute(
                            "INSERT INTO minutely(ssid, date, minute, total) VALUES(?,?,?,?)",
                            (ssid, date, minute, total),
                        )

                for name, data in app_usage.items():
                    if not isinstance(data, dict):
                        continue
                    entries = data.get("entries")
                    if not isinstance(entries, list):
                        continue
                    self._conn.executemany(
                        "INSERT INTO app_usage(ssid, app, ts, sent, recv) VALUES(?,?,?,?,?)",
                        [
                            (ssid, name, e.get("ts"), e.get("sent", 0), e.get("recv", 0))
                            for e in entries
                            if isinstance(e, dict)
                        ],
                    )

            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('limits', ?)",
                (json.dumps(limits),),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('_metadata', ?)",
                (json.dumps(metadata),),
            )
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('migrated', '1')")

        # Archive the imported JSON so it isn't re-read.
        self._archive_legacy_files()

    def _archive_legacy_files(self) -> None:
        """Rename the imported JSON files so they aren't re-read on later runs."""
        with contextlib.suppress(OSError):
            self.data_file.rename(self.data_file.with_name(self.data_file.name + ".migrated"))
        with contextlib.suppress(OSError):
            self.limits_file.rename(self.limits_file.with_name(self.limits_file.name + ".migrated"))

    def _read_raw_data(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Read per-SSID state blobs and metadata from the database."""
        data: dict[str, Any] = {}
        for ssid, state_json in self._conn.execute("SELECT ssid, state FROM ssids"):
            try:
                state = json.loads(state_json)
            except (ValueError, TypeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            data[ssid] = state

        metadata: dict[str, Any] = {}
        row = self._conn.execute("SELECT value FROM meta WHERE key='_metadata'").fetchone()
        if row:
            try:
                metadata = json.loads(row[0])
            except (ValueError, TypeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
        return data, metadata

    def _merge_config_from_disk(self) -> None:
        """Adopt config-style edits made by other processes before writing.

        The daemon keeps long-lived in-memory counters while the CLI is a short
        lived process that edits gateway/app lists and alert settings. Without a
        merge, whichever process saves last silently discards the other's edits.
        Disk wins for every config field except those this process modified (see
        _dirty_config), which are kept from memory.
        """
        raw = self._read_raw_data()
        if raw is None:
            self._dirty_config.clear()
            return
        fresh_usage, fresh_metadata = raw

        for ssid, disk_ssid in fresh_usage.items():
            if not isinstance(disk_ssid, dict):
                continue
            if ssid not in self.usage_data:
                self.usage_data[ssid] = self._validate_and_migrate_data({ssid: disk_ssid})[ssid]
                continue
            for key in self._CONFIG_KEYS:
                if (ssid, key) in self._dirty_config:
                    continue
                if key in disk_ssid:
                    self.usage_data[ssid][key] = disk_ssid[key]

        if "alert_settings" in fresh_metadata and ("", "alert_settings") not in self._dirty_config:
            self._metadata["alert_settings"] = fresh_metadata["alert_settings"]
            self._load_alert_settings()  # keep the daemon's runtime copy in sync
        self._dirty_config.clear()

    def _check_and_migrate_legacy_data(self) -> None:
        """
        Check for legacy data in ~/.cache and migrate to new XDG location if found.
        Only migrates if the new data file doesn't already exist.
        """
        if self.data_file.exists():
            return

        legacy_data = Path.home() / ".cache" / "wifi_usage.json"
        legacy_limits = Path.home() / ".cache" / "wifi_limits.json"

        if legacy_data.exists():
            print(f"📦 Migrating data from {legacy_data} to {self.data_file}...", file=sys.stderr)
            try:
                self.data_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(legacy_data), str(self.data_file))
                if legacy_limits.exists():
                    shutil.move(str(legacy_limits), str(self.limits_file))
                print("✅ Migration successful", file=sys.stderr)
            except Exception as e:
                print(f"❌ Migration failed: {e}")

    def load_data(self) -> dict[str, Any]:
        """
        Load usage data from the SQLite database.

        Returns:
            Dict[str, Any]: The loaded usage data.
        """
        return self._load_data_unlocked()

    def _load_data_unlocked(self) -> dict[str, Any]:
        """Rebuild the in-memory usage data from the database."""
        self.usage_data = {}
        self._synced = {}
        self._dirty_days = set()
        self._dirty_ssids = set()

        row = self._conn.execute("SELECT value FROM meta WHERE key='_metadata'").fetchone()
        self._metadata = {}
        if row:
            try:
                meta = json.loads(row[0])
                if isinstance(meta, dict):
                    self._metadata = meta
            except (ValueError, TypeError):
                pass

        raw: dict[str, Any] = {}
        state_by_ssid: dict[str, dict[str, Any]] = {}
        for ssid, state_json in self._conn.execute("SELECT ssid, state FROM ssids"):
            try:
                state = json.loads(state_json)
            except (ValueError, TypeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            state_by_ssid[ssid] = state
            raw[ssid] = {
                **{k: v for k, v in state.items() if k != "app_pids"},
                "daily": {},
                "app_usage": {},
            }

        for (
            ssid,
            date,
            rx,
            tx,
            sessions,
            first_c,
            last_c,
            prx,
            ptx,
            cdur,
            dpoints,
        ) in self._conn.execute(
            "SELECT ssid, date, rx, tx, sessions, first_connection, last_connection, "
            "peak_rx_rate, peak_tx_rate, connection_duration, data_points FROM daily"
        ):
            if ssid not in raw:
                continue
            raw[ssid]["daily"][date] = {
                "rx": rx,
                "tx": tx,
                "sessions": sessions,
                "first_connection": first_c,
                "last_connection": last_c,
                "date": date,
                "peak_rx_rate": prx,
                "peak_tx_rate": ptx,
                "connection_duration": cdur,
                "data_points": dpoints,
                "hourly": {},
                "minutely": {},
            }

        for ssid, date, hour, total in self._conn.execute(
            "SELECT ssid, date, hour, total FROM hourly"
        ):
            if ssid in raw and date in raw[ssid]["daily"]:
                raw[ssid]["daily"][date].setdefault("hourly", {})[hour] = total
        for ssid, date, minute, total in self._conn.execute(
            "SELECT ssid, date, minute, total FROM minutely"
        ):
            if ssid in raw and date in raw[ssid]["daily"]:
                raw[ssid]["daily"][date].setdefault("minutely", {})[minute] = total

        # App usage: load a rolling window into memory (alert windows are hours
        # to a couple of days); arbitrary ranges are queried from the DB on
        # demand via get_app_usage_range.
        cutoff = (datetime.now() - timedelta(days=Config.APP_LOAD_DAYS)).isoformat()
        for ssid, app, ts, sent, recv in self._conn.execute(
            "SELECT ssid, app, ts, sent, recv FROM app_usage WHERE ts >= ? ORDER BY ts",
            (cutoff,),
        ):
            if ssid not in raw:
                continue
            au = raw[ssid]["app_usage"].setdefault(app, {"entries": [], "pids": {}})
            au["entries"].append({"ts": ts, "sent": sent, "recv": recv})

        for ssid, state in state_by_ssid.items():
            pids = state.get("app_pids", {})
            if isinstance(pids, dict):
                for app, pdata in pids.items():
                    if app in raw[ssid]["app_usage"] and isinstance(pdata, dict):
                        raw[ssid]["app_usage"][app]["pids"] = pdata

        self.usage_data = self._validate_and_migrate_data(raw)
        for ssid, ssid_data in self.usage_data.items():
            for app, data in ssid_data.get("app_usage", {}).items():
                if isinstance(data, dict):
                    self._synced[(ssid, app)] = len(data.get("entries", []))
        return self.usage_data

    def load_limits(self) -> dict[str, Any]:
        """
        Load limits data from the database.

        Returns:
            Dict[str, Any]: The loaded limits data.
        """
        self.limits_data = self._read_limits()
        return self.limits_data

    def _read_limits(self) -> dict[str, Any]:
        """Read limits from the database (empty when missing or corrupt)."""
        row = self._conn.execute("SELECT value FROM meta WHERE key='limits'").fetchone()
        if row:
            try:
                limits = json.loads(row[0])
                if isinstance(limits, dict):
                    return limits
            except (ValueError, TypeError):
                pass
        return {}

    def refresh_limits(self) -> None:
        """Adopt limit edits made by other processes (keeps the copy on failure)."""
        with contextlib.suppress(sqlite3.Error):
            self.limits_data = self._read_limits()

    def _edit_limits(self, edit: Callable[[dict[str, Any]], None]) -> None:
        """Apply an edit to the stored limits in one read-modify-write transaction.

        The daemon's copy can be stale, so writing it back wholesale would undo
        limits the CLI has just set or removed.
        """
        try:
            with self._write_transaction():
                limits = self._read_limits()
                edit(limits)
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('limits', ?)",
                    (json.dumps(limits),),
                )
            self.limits_data = limits
        except (sqlite3.Error, OSError) as e:
            print(f"Error saving limits: {e}")
            edit(self.limits_data)

    def save_data(self) -> bool:
        """
        Persist usage data to the database incrementally.

        Only the changed parts are written: per-SSID state blobs, buckets
        mutated since the last save, and new app-usage entries. History is
        never rewritten, so cost is independent of how much data exists.

        Returns:
            bool: True if save was successful, False otherwise.
        """
        try:
            with self._write_transaction():
                self._merge_config_from_disk()
                self._save_data_unlocked()
            return True
        except (sqlite3.Error, OSError) as e:
            print(f"Error saving data: {e}")
            return False

    def _save_data_unlocked(self) -> bool:
        """Write changed usage data to the DB. Caller holds the write transaction."""
        # Only SSIDs this process actually mutated are rewritten — a short-lived
        # CLI process (e.g. a gateway edit) must not clobber the daemon's newer
        # counters for SSIDs it never touched.
        for ssid in self._dirty_ssids:
            ssid_data = self.usage_data.get(ssid)
            if not isinstance(ssid_data, dict):
                continue
            state = {k: v for k, v in ssid_data.items() if k not in ("daily", "app_usage")}
            app_pids = {
                name: data.get("pids", {})
                for name, data in ssid_data.get("app_usage", {}).items()
                if isinstance(data, dict) and data.get("pids")
            }
            state["app_pids"] = app_pids
            self._conn.execute(
                "INSERT INTO ssids(ssid, state) VALUES(?, ?) "
                "ON CONFLICT(ssid) DO UPDATE SET state=excluded.state",
                (ssid, json.dumps(state)),
            )
        self._dirty_ssids.clear()

        for ssid, date in list(self._dirty_days):
            day = self.usage_data.get(ssid, {}).get("daily", {}).get(date)
            self._conn.execute("DELETE FROM hourly WHERE ssid=? AND date=?", (ssid, date))
            self._conn.execute("DELETE FROM minutely WHERE ssid=? AND date=?", (ssid, date))
            if not isinstance(day, dict):
                # Bucket removed from memory (cleanup) — clear its rows too.
                self._conn.execute("DELETE FROM daily WHERE ssid=? AND date=?", (ssid, date))
                continue
            self._conn.execute(
                "INSERT INTO daily(ssid, date, rx, tx, sessions, first_connection, "
                "last_connection, peak_rx_rate, peak_tx_rate, connection_duration, "
                "data_points) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(ssid, date) DO UPDATE SET "
                "rx=excluded.rx, tx=excluded.tx, sessions=excluded.sessions, "
                "first_connection=excluded.first_connection, "
                "last_connection=excluded.last_connection, "
                "peak_rx_rate=excluded.peak_rx_rate, "
                "peak_tx_rate=excluded.peak_tx_rate, "
                "connection_duration=excluded.connection_duration, "
                "data_points=excluded.data_points",
                (
                    ssid,
                    date,
                    day.get("rx", 0),
                    day.get("tx", 0),
                    day.get("sessions", 0),
                    day.get("first_connection"),
                    day.get("last_connection"),
                    day.get("peak_rx_rate", 0),
                    day.get("peak_tx_rate", 0),
                    day.get("connection_duration", 0),
                    day.get("data_points", 0),
                ),
            )
            for hour, total in (day.get("hourly") or {}).items():
                self._conn.execute(
                    "INSERT INTO hourly(ssid, date, hour, total) VALUES(?,?,?,?)",
                    (ssid, date, hour, total),
                )
            for minute, total in (day.get("minutely") or {}).items():
                self._conn.execute(
                    "INSERT INTO minutely(ssid, date, minute, total) VALUES(?,?,?,?)",
                    (ssid, date, minute, total),
                )
        self._dirty_days.clear()

        for ssid, ssid_data in self.usage_data.items():
            for app, data in ssid_data.get("app_usage", {}).items():
                if not isinstance(data, dict):
                    continue
                entries = data.get("entries", [])
                synced = self._synced.get((ssid, app), 0)
                if synced < len(entries):
                    self._conn.executemany(
                        "INSERT INTO app_usage(ssid, app, ts, sent, recv) VALUES(?,?,?,?,?)",
                        [
                            (ssid, app, e.get("ts"), e.get("sent", 0), e.get("recv", 0))
                            for e in entries[synced:]
                            if isinstance(e, dict)
                        ],
                    )
                    self._synced[(ssid, app)] = len(entries)

        self._conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('_metadata', ?)",
            (json.dumps(self._metadata),),
        )
        return True

    def backup(self, destination: Path | None = None) -> Path:
        """
        Create a consistent snapshot of the database via SQLite's backup API.

        Unlike a raw file copy, ``Connection.backup`` reads through the live
        connection (WAL included), so the result is transactionally consistent
        even while the daemon is mid-write.

        Args:
            destination: Target file path. Defaults to a timestamped
                ``wifi_usage-YYYYMMDD-HHMMSS.bak`` next to the live database.

        Returns:
            Path: The backup file that was created.
        """
        if destination is None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            destination = self.db_file.with_name(f"wifi_usage-{stamp}.bak")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(destination)) as dest_conn:
            self._conn.backup(dest_conn)
        return destination

    def _load_alert_settings(self) -> None:
        """Load alert settings from metadata."""
        saved = self._metadata.get("alert_settings", {})
        if "threshold_bytes" in saved:
            self._alert_settings["threshold_bytes"] = saved["threshold_bytes"]
        if "window_hours" in saved:
            self._alert_settings["window_hours"] = saved["window_hours"]

    def set_alert_settings(
        self,
        threshold_bytes: int | None = None,
        window_hours: float | None = None,
    ) -> None:
        """
        Configure high-usage alert threshold and time window.

        Args:
            threshold_bytes: Usage threshold in bytes. None keeps current value.
            window_hours: Time window in hours. None keeps current value.
        """
        if threshold_bytes is not None:
            self._alert_settings["threshold_bytes"] = threshold_bytes
        if window_hours is not None:
            self._alert_settings["window_hours"] = window_hours
        self._metadata["alert_settings"] = self._alert_settings
        self._dirty_config.add(("", "alert_settings"))
        self.save_data()

    def get_alert_settings(self) -> dict[str, Any]:
        """Get current alert settings."""
        return self._alert_settings.copy()

    # --- Gateway management ---

    def get_known_gateways(self, ssid: str) -> list[dict[str, Any]]:
        """Get known safe gateways for an SSID."""
        if ssid not in self.usage_data:
            return []
        return self.usage_data[ssid].get("known_gateways", [])

    def is_known_gateway(self, ssid: str, gateway_ip: str, gateway_mac: str | None = None) -> bool:
        """Check if a gateway is already marked as safe (match by IP)."""
        known = self.get_known_gateways(ssid)
        return any(gw.get("ip") == gateway_ip for gw in known)

    def add_known_gateway(
        self,
        ssid: str,
        gateway_ip: str,
        gateway_mac: str | None = None,
        vendor: str | None = None,
    ) -> None:
        """Mark a gateway as safe for an SSID."""
        if ssid not in self.usage_data:
            self.usage_data[ssid] = {}
        gateways = self.usage_data[ssid].setdefault("known_gateways", [])
        # Don't add duplicates
        for gw in gateways:
            if gw.get("ip") == gateway_ip:
                return
        gateways.append(
            {
                "ip": gateway_ip,
                "mac": gateway_mac,
                "vendor": vendor,
                "added": datetime.now().isoformat(),
            }
        )
        self._dirty_config.add((ssid, "known_gateways"))
        self._dirty_ssids.add(ssid)
        self.save_data()

    def remove_known_gateway(self, ssid: str, gateway_ip: str) -> bool:
        """Remove a gateway from the safe list."""
        if ssid not in self.usage_data:
            return False
        gateways = self.usage_data[ssid].get("known_gateways", [])
        for i, gw in enumerate(gateways):
            if gw.get("ip") == gateway_ip:
                gateways.pop(i)
                self._dirty_config.add((ssid, "known_gateways"))
                self._dirty_ssids.add(ssid)
                self.save_data()
                return True
        return False

    def get_blocked_gateways(self, ssid: str) -> list[dict[str, Any]]:
        """Get blocked gateways for an SSID."""
        if ssid not in self.usage_data:
            return []
        return self.usage_data[ssid].get("blocked_gateways", [])

    def is_blocked_gateway(
        self, ssid: str, gateway_ip: str, gateway_mac: str | None = None
    ) -> bool:
        """Check if a gateway is blocked (notifications suppressed)."""
        blocked = self.get_blocked_gateways(ssid)
        return any(gw.get("ip") == gateway_ip for gw in blocked)

    def add_blocked_gateway(
        self,
        ssid: str,
        gateway_ip: str,
        gateway_mac: str | None = None,
        vendor: str | None = None,
    ) -> None:
        """Block a gateway (suppress notifications for it)."""
        if ssid not in self.usage_data:
            self.usage_data[ssid] = {}
        gateways = self.usage_data[ssid].setdefault("blocked_gateways", [])
        for gw in gateways:
            if gw.get("ip") == gateway_ip:
                return
        gateways.append(
            {
                "ip": gateway_ip,
                "mac": gateway_mac,
                "vendor": vendor,
                "added": datetime.now().isoformat(),
            }
        )
        self._dirty_config.add((ssid, "blocked_gateways"))
        self._dirty_ssids.add(ssid)
        self.save_data()

    def remove_blocked_gateway(self, ssid: str, gateway_ip: str) -> bool:
        """Remove a gateway from the blocked list."""
        if ssid not in self.usage_data:
            return False
        gateways = self.usage_data[ssid].get("blocked_gateways", [])
        for i, gw in enumerate(gateways):
            if gw.get("ip") == gateway_ip:
                gateways.pop(i)
                self._dirty_config.add((ssid, "blocked_gateways"))
                self._dirty_ssids.add(ssid)
                self.save_data()
                return True
        return False

    # --- App safe-list and kill-list ---

    def is_safe_app(self, ssid: str, app_name: str) -> bool:
        """Check if an app is marked as safe (won't trigger alert or kill)."""
        if ssid not in self.usage_data:
            return False
        ssid_data = self.usage_data[ssid]
        if app_name in ssid_data.get("safe_apps", []):
            return True
        return app_name in ssid_data.get("safe_apps_onetime", [])

    def consume_safe_onetime(self, ssid: str, app_name: str) -> None:
        """Remove app from one-time safe list after use."""
        if ssid not in self.usage_data:
            return
        one_time = self.usage_data[ssid].get("safe_apps_onetime", [])
        if app_name in one_time:
            one_time.remove(app_name)
            self._dirty_config.add((ssid, "safe_apps_onetime"))
            self._dirty_ssids.add(ssid)
            self.save_data()

    def mark_app_safe(self, ssid: str, app_name: str, always: bool = False) -> None:
        """Mark an app as safe for an SSID.

        Args:
            ssid: Network SSID.
            app_name: Process/command name.
            always: If True, permanent. If False, one-time (consumed on next match).
        """
        if ssid not in self.usage_data:
            self.usage_data[ssid] = {}
        if always:
            safe_apps = self.usage_data[ssid].setdefault("safe_apps", [])
            if app_name not in safe_apps:
                safe_apps.append(app_name)
            self._dirty_config.add((ssid, "safe_apps"))
            self._dirty_ssids.add(ssid)
        else:
            safe_onetime = self.usage_data[ssid].setdefault("safe_apps_onetime", [])
            if app_name not in safe_onetime:
                safe_onetime.append(app_name)
            self._dirty_config.add((ssid, "safe_apps_onetime"))
            self._dirty_ssids.add(ssid)
        self.save_data()

    def is_kill_app(self, ssid: str, app_name: str) -> bool:
        """Check if an app should be auto-killed when exceeding limits."""
        if ssid not in self.usage_data:
            return False
        ssid_data = self.usage_data[ssid]
        if app_name in ssid_data.get("kill_apps", []):
            return True
        return app_name in ssid_data.get("kill_apps_onetime", [])

    def consume_kill_onetime(self, ssid: str, app_name: str) -> None:
        """Remove app from one-time kill list after use."""
        if ssid not in self.usage_data:
            return
        one_time = self.usage_data[ssid].get("kill_apps_onetime", [])
        if app_name in one_time:
            one_time.remove(app_name)
            self._dirty_config.add((ssid, "kill_apps_onetime"))
            self._dirty_ssids.add(ssid)
            self.save_data()

    def mark_app_kill(self, ssid: str, app_name: str, always: bool = False) -> None:
        """Mark an app to be killed when exceeding limits.

        Args:
            ssid: Network SSID.
            app_name: Process/command name.
            always: If True, permanent. If False, one-time (consumed on next match).
        """
        if ssid not in self.usage_data:
            self.usage_data[ssid] = {}
        if always:
            kill_apps = self.usage_data[ssid].setdefault("kill_apps", [])
            if app_name not in kill_apps:
                kill_apps.append(app_name)
            self._dirty_config.add((ssid, "kill_apps"))
            self._dirty_ssids.add(ssid)
        else:
            kill_onetime = self.usage_data[ssid].setdefault("kill_apps_onetime", [])
            if app_name not in kill_onetime:
                kill_onetime.append(app_name)
            self._dirty_config.add((ssid, "kill_apps_onetime"))
            self._dirty_ssids.add(ssid)
        self.save_data()

    def kill_app(self, app_name: str) -> int:
        """Kill all processes with the given name. Returns number killed."""
        import psutil as _psutil

        killed = 0
        for proc in _psutil.process_iter(["pid", "name"]):
            try:
                if proc.info["name"] == app_name and proc.info["pid"] != os.getpid():
                    proc.kill()
                    killed += 1
            except (_psutil.NoSuchProcess, _psutil.AccessDenied):
                continue
        return killed

    def _validate_and_migrate_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """
        Validate and migrate data structure for backward compatibility.

        Args:
            data (Dict[str, Any]): The raw loaded data.

        Returns:
            Dict[str, Any]: Validated and structured data.
        """
        validated_data = {}

        for ssid, ssid_data in data.items():
            if not isinstance(ssid_data, dict):
                continue

            # Initialize validated SSID data
            validated_ssid = {
                "total_rx": ssid_data.get("total_rx", 0),
                "total_tx": ssid_data.get("total_tx", 0),
                "first_seen": ssid_data.get("first_seen", datetime.now().isoformat()),
                "last_seen": ssid_data.get("last_seen", datetime.now().isoformat()),
                "connection_count": ssid_data.get("connection_count", 1),
                "daily": ssid_data.get("daily", {}),
                "sessions": ssid_data.get("sessions", []),
                "peak_rx_rate": ssid_data.get("peak_rx_rate", 0),
                "peak_tx_rate": ssid_data.get("peak_tx_rate", 0),
                "last_interface_rx": ssid_data.get("last_interface_rx", 0),
                "last_interface_tx": ssid_data.get("last_interface_tx", 0),
                "session_start_rx": ssid_data.get("session_start_rx", 0),
                "session_start_tx": ssid_data.get("session_start_tx", 0),
                "gateway_ip": ssid_data.get("gateway_ip"),
                "app_usage": ssid_data.get("app_usage", {}),
                "known_gateways": ssid_data.get("known_gateways", []),
                "blocked_gateways": ssid_data.get("blocked_gateways", []),
                "safe_apps": ssid_data.get("safe_apps", []),
                "safe_apps_onetime": ssid_data.get("safe_apps_onetime", []),
                "kill_apps": ssid_data.get("kill_apps", []),
                "kill_apps_onetime": ssid_data.get("kill_apps_onetime", []),
                "accuracy_stats": ssid_data.get(
                    "accuracy_stats",
                    {
                        "total_measurements": 0,
                        "successful_measurements": 0,
                        "last_accuracy_check": datetime.now().isoformat(),
                        "accuracy_score": 1.0,
                    },
                ),
            }

            # Validate daily data structure - preserve all fields
            validated_daily = {}
            for date, daily_data in validated_ssid["daily"].items():
                if isinstance(daily_data, dict):
                    validated_daily[date] = {
                        "rx": daily_data.get("rx", 0),
                        "tx": daily_data.get("tx", 0),
                        "sessions": daily_data.get("sessions", 0),
                        "first_connection": daily_data.get("first_connection"),
                        "last_connection": daily_data.get("last_connection"),
                        "date": daily_data.get("date"),
                        "peak_rx_rate": daily_data.get("peak_rx_rate", 0),
                        "peak_tx_rate": daily_data.get("peak_tx_rate", 0),
                        "connection_duration": daily_data.get("connection_duration", 0),
                        "data_points": daily_data.get("data_points", 0),
                        "hourly": daily_data.get("hourly", {}),
                        "minutely": daily_data.get("minutely", {}),
                    }

            validated_ssid["daily"] = validated_daily
            validated_data[ssid] = validated_ssid

        return validated_data

    def update_usage(
        self,
        ssid: str,
        rx_bytes: int,
        tx_bytes: int,
        timestamp: datetime | None = None,
        rx_rate: float = 0,
        tx_rate: float = 0,
        gateway_ip: str | None = None,
        max_gap_seconds: float = 5.0,
    ) -> None:
        """
        Update usage data for a specific SSID using delta-based tracking.

        Args:
            ssid (str): The SSID name.
            rx_bytes (int): Current total RX bytes from interface.
            tx_bytes (int): Current total TX bytes from interface.
            timestamp (datetime, optional): Measurement timestamp. Defaults to now.
            rx_rate (float, optional): Current download rate. Defaults to 0.
            tx_rate (float, optional): Current upload rate. Defaults to 0.
            max_gap_seconds (float, optional): Timestamp gap above which the
                accumulated counter delta is discarded (daemon restart/sleep).
                Callers with a slow polling interval should raise this.
        """
        if timestamp is None:
            timestamp = datetime.now()

        today = timestamp.strftime("%Y-%m-%d")

        # Auto-cleanup old data (90 days) once per day
        self._auto_cleanup_if_needed()

        # Initialize SSID data if not exists
        if ssid not in self.usage_data:
            self.usage_data[ssid] = {
                "total_rx": 0,
                "total_tx": 0,
                "first_seen": timestamp.isoformat(),
                "last_seen": timestamp.isoformat(),
                "connection_count": 1,
                "daily": {},
                "sessions": [],
                "peak_rx_rate": 0,
                "peak_tx_rate": 0,
                "last_interface_rx": rx_bytes,
                "last_interface_tx": tx_bytes,
                "session_start_rx": rx_bytes,
                "session_start_tx": tx_bytes,
                "gateway_ip": gateway_ip,
                "app_usage": {},
                "accuracy_stats": {
                    "total_measurements": 0,
                    "successful_measurements": 0,
                    "last_accuracy_check": timestamp.isoformat(),
                    "accuracy_score": 1.0,
                },
            }
        else:
            # Ensure fields exist (for backward compatibility). An SSID can be
            # created in memory by a config edit (e.g. add_known_gateway) with
            # no counters yet, so backfill the full default structure — updating
            # it must never KeyError on total_rx/daily/accuracy_stats.
            ssid_data = self.usage_data[ssid]
            defaults: list[tuple[str, Any]] = [
                ("total_rx", 0),
                ("total_tx", 0),
                ("first_seen", timestamp.isoformat()),
                ("last_seen", timestamp.isoformat()),
                ("connection_count", 1),
                ("daily", {}),
                ("sessions", []),
                ("peak_rx_rate", 0),
                ("peak_tx_rate", 0),
                ("last_interface_rx", rx_bytes),
                ("last_interface_tx", tx_bytes),
                ("session_start_rx", rx_bytes),
                ("session_start_tx", tx_bytes),
                ("gateway_ip", None),
                ("app_usage", {}),
                (
                    "accuracy_stats",
                    {
                        "total_measurements": 0,
                        "successful_measurements": 0,
                        "last_accuracy_check": timestamp.isoformat(),
                        "accuracy_score": 1.0,
                    },
                ),
            ]
            for field, default in defaults:
                if field not in ssid_data:
                    ssid_data[field] = default
            # Update gateway IP if we have one
            if gateway_ip:
                ssid_data["gateway_ip"] = gateway_ip

        ssid_data = self.usage_data[ssid]

        # Calculate deltas from last measurement
        last_rx = ssid_data.get("last_interface_rx", rx_bytes)
        last_tx = ssid_data.get("last_interface_tx", tx_bytes)

        # Detect large time gaps (daemon restart, sleep/resume)
        # A gap > 5s means we missed traffic — don't count the accumulated delta
        last_seen_str = ssid_data.get("last_seen")
        large_gap = False
        if last_seen_str:
            try:
                last_seen = datetime.fromisoformat(last_seen_str)
                gap_seconds = (timestamp - last_seen).total_seconds()
                if gap_seconds > max_gap_seconds:
                    large_gap = True
            except ValueError:
                pass

        if large_gap or rx_bytes < last_rx or tx_bytes < last_tx:
            # Interface counters were reset or there's a large time gap.
            # Start fresh from current counter values.
            ssid_data["session_start_rx"] = rx_bytes
            ssid_data["session_start_tx"] = tx_bytes
            rx_delta = 0
            tx_delta = 0
        else:
            # Normal case: calculate deltas
            rx_delta = rx_bytes - last_rx
            tx_delta = tx_bytes - last_tx

        # Update totals with deltas
        ssid_data["total_rx"] += rx_delta
        ssid_data["total_tx"] += tx_delta
        ssid_data["last_seen"] = timestamp.isoformat()

        # Update interface tracking
        ssid_data["last_interface_rx"] = rx_bytes
        ssid_data["last_interface_tx"] = tx_bytes

        # Initialize daily data if not exists for today
        if today not in ssid_data["daily"]:
            ssid_data["daily"][today] = {
                "rx": 0,
                "tx": 0,
                "sessions": 0,
                "first_connection": timestamp.isoformat(),
                "last_connection": timestamp.isoformat(),
                "date": today,
                "peak_rx_rate": 0,
                "peak_tx_rate": 0,
                "connection_duration": 0,
                "data_points": 0,
                "hourly": {},
                "minutely": {},
            }

        # Get daily data and update it
        daily_data = ssid_data["daily"][today]
        self._dirty_days.add((ssid, today))
        self._dirty_ssids.add(ssid)
        daily_data["rx"] = daily_data.get("rx", 0) + rx_delta
        daily_data["tx"] = daily_data.get("tx", 0) + tx_delta
        daily_data["last_connection"] = timestamp.isoformat()

        # Track hourly data for graph fallback
        hour_key = timestamp.strftime("%H")
        hourly = daily_data.setdefault("hourly", {})
        hourly[hour_key] = hourly.get(hour_key, 0) + rx_delta + tx_delta

        # Track per-minute data for 1h graph
        minute_key = timestamp.strftime("%H:%M")
        minutely = daily_data.setdefault("minutely", {})
        minutely[minute_key] = minutely.get(minute_key, 0) + rx_delta + tx_delta
        if len(minutely) > Config.MINUTELY_MAX_ENTRIES:
            oldest = min(minutely.keys())
            del minutely[oldest]

        # Safely update peak rates
        current_peak_rx = daily_data.get("peak_rx_rate", 0) or 0
        current_peak_tx = daily_data.get("peak_tx_rate", 0) or 0
        daily_data["peak_rx_rate"] = max(current_peak_rx, rx_rate)
        daily_data["peak_tx_rate"] = max(current_peak_tx, tx_rate)

        # Update data points counter
        daily_data["data_points"] = daily_data.get("data_points", 0) + 1

        # Update accuracy stats
        accuracy_stats = ssid_data["accuracy_stats"]
        accuracy_stats["total_measurements"] += 1
        accuracy_stats["successful_measurements"] += 1
        accuracy_stats["last_accuracy_check"] = timestamp.isoformat()

        # Calculate accuracy score (simple heuristic)
        if accuracy_stats["total_measurements"] > 0:
            accuracy_stats["accuracy_score"] = min(
                1.0,
                accuracy_stats["successful_measurements"] / accuracy_stats["total_measurements"],
            )

    def get_session_usage(self, ssid: str, current_rx: int, current_tx: int) -> tuple:
        """
        Get current session usage for an SSID.

        Args:
            ssid (str): The SSID name.
            current_rx (int): Current interface RX bytes.
            current_tx (int): Current interface TX bytes.

        Returns:
            tuple: (session_rx, session_tx) usage in bytes.
        """
        if ssid not in self.usage_data:
            return 0, 0

        ssid_data = self.usage_data[ssid]
        session_start_rx = ssid_data.get("session_start_rx", current_rx)
        session_start_tx = ssid_data.get("session_start_tx", current_tx)

        # Calculate session usage (current interface stats - session start)
        session_rx = max(0, current_rx - session_start_rx)
        session_tx = max(0, current_tx - session_start_tx)

        return session_rx, session_tx

    def compute_app_scale_factors(
        self,
        ssid: str,
        apps: list[dict[str, Any]],
        real_rx_delta: int | None = None,
        real_tx_delta: int | None = None,
    ) -> tuple[float, float]:
        """
        Compute per-cycle scaling factors so app usage estimates never
        exceed the real network delta.

        The /proc/{pid}/io based estimate (rchar - read_bytes) counts
        non-storage reads (page cache, IPC pipes) as network traffic, which
        massively overcounts for browsers. When the sum of estimates is
        larger than what the interface actually moved, scale each app's
        delta proportionally.

        Args:
            ssid: The SSID name.
            apps: List of app dicts with pid/name/bytes_sent/bytes_recv.
            real_rx_delta: Real interface RX delta since the last check.
            real_tx_delta: Real interface TX delta since the last check.

        Returns:
            (scale_sent, scale_recv) to apply to this cycle's deltas.
        """
        if not apps or real_rx_delta is None or real_tx_delta is None:
            return 1.0, 1.0

        app_usage = self.usage_data.get(ssid, {}).get("app_usage", {})
        est_sent = 0
        est_recv = 0

        for app in apps:
            pid = app.get("pid", 0)
            if not pid:
                continue
            name = app.get("name", "unknown")
            key = str(pid)
            prev = app_usage.get(name, {}).get("pids", {}).get(key, {})
            prev_sent = prev.get("sent", 0)
            prev_recv = prev.get("recv", 0)
            bytes_sent = app.get("bytes_sent", 0)
            bytes_recv = app.get("bytes_recv", 0)

            # First time seeing this PID: no delta this cycle
            if prev_sent == 0 and prev_recv == 0:
                continue
            if bytes_sent < prev_sent or bytes_recv < prev_recv:
                est_sent += bytes_sent
                est_recv += bytes_recv
            else:
                est_sent += max(0, bytes_sent - prev_sent)
                est_recv += max(0, bytes_recv - prev_recv)

        scale_sent = 1.0
        scale_recv = 1.0
        if est_recv > 0 and est_recv > real_rx_delta:
            scale_recv = real_rx_delta / est_recv
        if est_sent > 0 and est_sent > real_tx_delta:
            scale_sent = real_tx_delta / est_sent
        return scale_sent, scale_recv

    def _adjust_synced(self, key: tuple[str, str], old_len: int, new_len: int) -> None:
        """Keep the persisted-entry watermark consistent after a head-trim."""
        trimmed = old_len - new_len
        if trimmed > 0:
            synced = self._synced.get(key, 0)
            self._synced[key] = max(0, synced - trimmed)

    def update_app_usage(
        self,
        ssid: str,
        app_name: str,
        bytes_sent: int,
        bytes_recv: int,
        timestamp: datetime | None = None,
        pid: int = 0,
        scale_sent: float = 1.0,
        scale_recv: float = 1.0,
    ) -> None:
        """
        Track per-app network usage with a rolling 1-hour window.
        Stores DELTAS (usage since last check), not cumulative values.
        Tracks by PID to handle multiple processes with the same name.

        Args:
            ssid: The SSID name.
            app_name: Process/command name.
            bytes_sent: Cumulative bytes sent by this app (from /proc/pid/io).
            bytes_recv: Cumulative bytes received by this app (from /proc/pid/io).
            timestamp: Current timestamp.
            pid: Process ID for accurate delta tracking.
            scale_sent: Multiplier applied to this cycle's send delta.
            scale_recv: Multiplier applied to this cycle's receive delta.
        """
        if ssid not in self.usage_data:
            return

        if timestamp is None:
            timestamp = datetime.now()

        ssid_data = self.usage_data[ssid]
        app_usage = ssid_data.setdefault("app_usage", {})
        self._dirty_ssids.add(ssid)

        if app_name not in app_usage:
            app_usage[app_name] = {"entries": [], "pids": {}}

        app_data = app_usage[app_name]
        entries = app_data["entries"]
        pids = app_data.setdefault("pids", {})
        cutoff = timestamp - timedelta(days=Config.CLEANUP_DAYS)
        cutoff_iso = cutoff.isoformat()

        # Remove entries older than cleanup threshold
        old_len = len(entries)
        entries[:] = [e for e in entries if e.get("ts", "") > cutoff_iso]
        self._adjust_synced((ssid, app_name), old_len, len(entries))

        # Track delta per PID
        pid_key = str(pid)
        pids.setdefault(pid_key, {"sent": 0, "recv": 0})
        prev_sent = pids[pid_key]["sent"]
        prev_recv = pids[pid_key]["recv"]

        # First time seeing this PID: save baseline, don't record entry
        if prev_sent == 0 and prev_recv == 0:
            pids[pid_key] = {"sent": bytes_sent, "recv": bytes_recv}
            return

        delta_sent = max(0, bytes_sent - prev_sent) * scale_sent
        delta_recv = max(0, bytes_recv - prev_recv) * scale_recv

        # Handle counter reset (process restarted)
        if bytes_sent < prev_sent or bytes_recv < prev_recv:
            delta_sent = bytes_sent * scale_sent
            delta_recv = bytes_recv * scale_recv

        # Save current cumulative for this PID
        pids[pid_key] = {"sent": bytes_sent, "recv": bytes_recv}

        # Only add entry if there was actual usage
        if delta_sent > 0 or delta_recv > 0:
            entries.append(
                {
                    "ts": timestamp.isoformat(),
                    "sent": delta_sent,
                    "recv": delta_recv,
                }
            )

    def record_app_deltas(
        self,
        ssid: str,
        deltas: dict[str, dict[str, int]],
        timestamp: datetime | None = None,
    ) -> None:
        """
        Record per-app network usage deltas supplied directly (e.g. from the
        accurate root conntrack collector). Appends an entry per app with the
        bytes already expressed as a delta for this cycle.

        Args:
            ssid: The SSID name.
            deltas: Mapping of app name -> {"sent": int, "recv": int}.
            timestamp: Current timestamp.
        """
        if ssid not in self.usage_data:
            return

        if timestamp is None:
            timestamp = datetime.now()

        ssid_data = self.usage_data[ssid]
        app_usage = ssid_data.setdefault("app_usage", {})
        self._dirty_ssids.add(ssid)
        cutoff = timestamp - timedelta(days=Config.CLEANUP_DAYS)
        cutoff_iso = cutoff.isoformat()

        for name, delta in deltas.items():
            sent = delta.get("sent", 0)
            recv = delta.get("recv", 0)
            if sent <= 0 and recv <= 0:
                continue
            if name not in app_usage:
                app_usage[name] = {"entries": [], "pids": {}}
            entries = app_usage[name]["entries"]
            old_len = len(entries)
            entries[:] = [e for e in entries if e.get("ts", "") > cutoff_iso]
            self._adjust_synced((ssid, name), old_len, len(entries))
            entries.append(
                {
                    "ts": timestamp.isoformat(),
                    "sent": sent,
                    "recv": recv,
                }
            )

    def get_high_usage_apps(
        self, ssid: str, threshold_bytes: int = 5 * 1024**3, window_hours: int = 1
    ) -> list[dict[str, Any]]:
        """
        Get apps that exceed a data usage threshold within a time window.

        Args:
            ssid: The SSID name.
            threshold_bytes: Usage threshold in bytes (default 5GB).
            window_hours: Time window in hours (default 1).

        Returns:
            List of dicts with app name and usage info.
        """
        if ssid not in self.usage_data:
            return []

        app_usage = self.usage_data[ssid].get("app_usage", {})
        high_apps = []
        now = datetime.now()
        cutoff = now - timedelta(hours=window_hours)
        cutoff_iso = cutoff.isoformat()

        for app_name, data in app_usage.items():
            entries = data.get("entries", [])
            total_sent = 0
            total_recv = 0
            for entry in entries:
                if entry.get("ts", "") > cutoff_iso:
                    total_sent += entry.get("sent", 0)
                    total_recv += entry.get("recv", 0)

            total = total_sent + total_recv
            if total >= threshold_bytes:
                high_apps.append(
                    {
                        "name": app_name,
                        "bytes_sent": total_sent,
                        "bytes_recv": total_recv,
                        "total_bytes": total,
                    }
                )

        return sorted(high_apps, key=lambda x: x["total_bytes"], reverse=True)

    def get_app_usage_range(
        self,
        ssid: str,
        app_name: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Get app usage entries for any time range.

        Queries the database directly so historical ranges don't require
        loading every entry into memory.

        Args:
            ssid: The SSID name.
            app_name: Specific app name, or None for all apps.
            start: Start of time range (default: 24h ago).
            end: End of time range (default: now).

        Returns:
            Dict with app_name -> {entries, total_sent, total_recv, total}.
        """
        now = datetime.now()
        if start is None:
            start = now - timedelta(hours=24)
        if end is None:
            end = now

        start_iso = start.isoformat()
        end_iso = end.isoformat()

        result: dict[str, Any] = {}

        def _add(app: str, ts: str, sent: int, recv: int) -> None:
            entry = result.setdefault(
                app, {"entries": [], "total_sent": 0, "total_recv": 0, "total": 0}
            )
            entry["entries"].append({"ts": ts, "sent": sent, "recv": recv})
            entry["total_sent"] += sent
            entry["total_recv"] += recv
            entry["total"] += sent + recv

        if app_name:
            rows = self._conn.execute(
                "SELECT ts, sent, recv FROM app_usage WHERE ssid=? AND app=? AND ts BETWEEN ? AND ? "
                "ORDER BY ts",
                (ssid, app_name, start_iso, end_iso),
            )
            for ts, sent, recv in rows:
                _add(app_name, ts, sent, recv)
        else:
            rows = self._conn.execute(
                "SELECT app, ts, sent, recv FROM app_usage WHERE ssid=? AND ts BETWEEN ? AND ? "
                "ORDER BY ts",
                (ssid, start_iso, end_iso),
            )
            for app, ts, sent, recv in rows:
                _add(app, ts, sent, recv)

        return result

    def get_usage_for_graph(self, ssid: str, range_str: str = "24h") -> list:
        """
        Get usage data for the graph at the appropriate granularity.

        Args:
            ssid: The SSID name.
            range_str: A --range value like "1h", "24h", "45m", "14d", "2w", "3M".

        Returns:
            List of (label, bytes_used) tuples.
        """
        now = datetime.now()
        parsed = parse_range(range_str)

        if range_str == "1h":
            return self._get_minutely_graph(ssid, now, minutes=60)
        if parsed:
            unit, count = parsed
            if unit == "m":
                return self._get_minutely_graph(ssid, now, minutes=count)
            if unit == "h":
                return self._get_hourly_graph(ssid, now, hours=count)
            if unit == "d":
                return self._get_daily_graph(ssid, now, days=count)
            if unit == "w":
                return self._get_daily_graph(ssid, now, days=count * 7)
            if unit == "M":
                return self._get_monthly_graph(ssid, now, months=count)
        return self._get_hourly_graph(ssid, now, hours=24)

    def _get_minutely_graph(self, ssid: str, now: datetime, minutes: int = 60) -> list:
        """Per-minute usage for last N minutes."""
        result = []
        daily = self.usage_data.get(ssid, {}).get("daily", {})

        for m in range(minutes, -1, -1):
            ts = now - timedelta(minutes=m)
            minute_key = ts.strftime("%H:%M")
            day_key = ts.strftime("%Y-%m-%d")
            day_data = daily.get(day_key, {})
            total = day_data.get("minutely", {}).get(minute_key, 0)
            result.append((ts.strftime("%H:%M"), total))

        return result

    def _get_hourly_graph(self, ssid: str, now: datetime, hours: int = 24) -> list:
        """Per-hour usage for last N hours."""
        result = []
        daily = self.usage_data.get(ssid, {}).get("daily", {})

        for h in range(hours, -1, -1):
            ts = now - timedelta(hours=h)
            hour_key = ts.strftime("%H")
            day_key = ts.strftime("%Y-%m-%d")
            day_data = daily.get(day_key, {})
            total = day_data.get("hourly", {}).get(hour_key, 0)
            result.append((ts.strftime("%H:00"), total))

        return result

    def _get_daily_graph(self, ssid: str, now: datetime, days: int = 30) -> list:
        """Per-day usage for last N days."""
        result = []
        daily = self.usage_data.get(ssid, {}).get("daily", {})

        for d in range(days, -1, -1):
            ts = now - timedelta(days=d)
            day_key = ts.strftime("%Y-%m-%d")
            day_data = daily.get(day_key, {})
            total = day_data.get("rx", 0) + day_data.get("tx", 0)
            result.append((ts.strftime("%m-%d"), total))

        return result

    def _get_monthly_graph(self, ssid: str, now: datetime, months: int = 12) -> list:
        """Per-month usage for last N months."""
        result = []
        daily = self.usage_data.get(ssid, {}).get("daily", {})

        for m in range(months, -1, -1):
            year = now.year
            month = now.month - m
            while month <= 0:
                month += 12
                year -= 1
            month_key = f"{year}-{month:02d}"
            total = 0
            for day_key, day_data in daily.items():
                if day_key.startswith(month_key):
                    total += day_data.get("rx", 0) + day_data.get("tx", 0)
            result.append((month_key, total))

        return result

    def get_networks(self) -> list[dict[str, Any]]:
        """Get all saved networks with their gateway IPs and SSIDs."""
        networks = []
        for ssid, data in self.usage_data.items():
            if ssid.startswith("_"):
                continue
            networks.append(
                {
                    "ssid": ssid,
                    "gateway_ip": data.get("gateway_ip"),
                    "total_rx": data.get("total_rx", 0),
                    "total_tx": data.get("total_tx", 0),
                    "last_seen": data.get("last_seen"),
                }
            )
        return networks

    def get_usage_summary(self, ssid: str = "") -> dict[str, Any]:
        """
        Get usage summary for specific SSID or all SSIDs.

        Args:
            ssid (str, optional): Specific SSID to summarize. Defaults to None (all SSIDs).

        Returns:
            Dict[str, Any]: Summary dictionary.
        """
        if ssid:
            return self.usage_data.get(ssid, {})

        # Return summary for all SSIDs
        summary = {}
        total_rx = total_tx = 0

        for ssid_name, ssid_data in self.usage_data.items():
            # .get() defaults so a config-created SSID (no counters yet) can't KeyError
            total_rx = ssid_data.get("total_rx", 0)
            total_tx = ssid_data.get("total_tx", 0)
            summary[ssid_name] = {
                "total_usage": total_rx + total_tx,
                "total_rx": total_rx,
                "total_tx": total_tx,
                "connection_count": ssid_data.get("connection_count", 1),
                "first_seen": ssid_data.get("first_seen"),
                "last_seen": ssid_data.get("last_seen"),
            }
            total_rx += ssid_data["total_rx"]
            total_tx += ssid_data["total_tx"]

        summary["_totals"] = {
            "total_rx": total_rx,
            "total_tx": total_tx,
            "total_usage": total_rx + total_tx,
            "ssid_count": len(self.usage_data),
        }

        return summary

    def cleanup_old_data(self, days_to_keep: int = 30, include_daily: bool = False) -> int:
        """
        Remove per-minute and per-hour detail beyond the specified days.

        Daily totals are small and feed long-range graphs and forecasts, so they
        are kept unless include_daily is set.

        Args:
            days_to_keep (int, optional): Number of days to keep. Defaults to 30.
            include_daily (bool, optional): Also delete the daily totals.

        Returns:
            int: Number of day records cleaned.
        """
        cutoff_date = datetime.now() - timedelta(days=days_to_keep)
        cutoff_str = cutoff_date.strftime("%Y-%m-%d")

        removed_count = 0

        for ssid, ssid_data in self.usage_data.items():
            daily = ssid_data.get("daily", {})
            for date in [d for d in daily if d < cutoff_str]:
                day = daily[date]
                if not (include_daily or day.get("hourly") or day.get("minutely")):
                    continue
                self._conn.execute("DELETE FROM hourly WHERE ssid=? AND date=?", (ssid, date))
                self._conn.execute("DELETE FROM minutely WHERE ssid=? AND date=?", (ssid, date))
                if include_daily:
                    del daily[date]
                    self._conn.execute("DELETE FROM daily WHERE ssid=? AND date=?", (ssid, date))
                    self._dirty_days.discard((ssid, date))
                else:
                    day["hourly"] = {}
                    day["minutely"] = {}
                removed_count += 1

        # Purge app-usage rows older than the retention window from the DB.
        self._conn.execute(
            "DELETE FROM app_usage WHERE ts < ?",
            (cutoff_date.strftime("%Y-%m-%dT00:00:00"),),
        )

        # Update last cleanup timestamp
        if not hasattr(self, "_metadata"):
            self._metadata = {}
        self._metadata["last_cleanup"] = datetime.now().isoformat()

        return removed_count

    def _auto_cleanup_if_needed(self) -> None:
        """
        Automatically cleanup old data if it's been more than a day since last cleanup.
        """
        if not hasattr(self, "_metadata"):
            self._metadata = {}

        last_cleanup_str = self._metadata.get("last_cleanup")

        # Check if we need to run cleanup (once per day)
        should_cleanup = False
        if not last_cleanup_str:
            should_cleanup = True
        else:
            try:
                last_cleanup = datetime.fromisoformat(last_cleanup_str)
                # Run cleanup if it's been more than 24 hours
                if datetime.now() - last_cleanup > timedelta(hours=24):
                    should_cleanup = True
            except ValueError:
                should_cleanup = True

        if should_cleanup:
            removed_count = self.cleanup_old_data(Config.CLEANUP_DAYS)
            if removed_count > 0:
                print(
                    f"🧹 Auto-cleanup: Removed hourly detail from {removed_count} days (>{Config.CLEANUP_DAYS} days old)"
                )
            self.save_data()  # Persist last_cleanup so cleanup runs at most daily

    def update_limit_status(self, ssid: str, key: str, value: Any) -> None:
        """
        Update a specific status flag for an SSID limit.

        Args:
            ssid (str): The SSID to update.
            key (str): The status key (e.g., 'notified_80').
            value (Any): The value to set.
        """
        cached = self.limits_data.get(ssid)
        if cached is None:
            return
        basis = tuple(cached.get(k) for k in ("limit", "interval", "usage_from"))

        def edit(limits: dict[str, Any]) -> None:
            info = limits.get(ssid)
            # The status was computed from the cached limit; it says nothing
            # about one that has since been changed or removed.
            if info and basis == tuple(info.get(k) for k in ("limit", "interval", "usage_from")):
                info[key] = value

        self._edit_limits(edit)

    def set_limit(
        self,
        ssid: str,
        limit_bytes: int,
        interval: str = "monthly",
        usage_from: str | None = None,
    ) -> None:
        """
        Set data limit for specific SSID.

        Args:
            ssid (str): SSID to set limit for.
            limit_bytes (int): Limit in bytes.
            interval (str, optional): Interval ('daily', 'weekly', 'monthly'). Defaults to 'monthly'.
            usage_from (str, optional): Custom start date for usage calculation (YYYY-MM-DD).
        """

        def edit(limits: dict[str, Any]) -> None:
            info = limits.setdefault(ssid, {"created": datetime.now().isoformat()})
            # Reset notification flags when limit changes
            info.update(limit=limit_bytes, interval=interval, notified_80=False, notified_100=False)
            if usage_from:
                info["usage_from"] = usage_from

        self._edit_limits(edit)

    def get_limit(self, ssid: str) -> dict[str, Any] | None:
        """
        Get data limit for specific SSID.

        Args:
            ssid (str): SSID to get limit for.

        Returns:
            Optional[Dict[str, Any]]: Limit data or None.
        """
        return self.limits_data.get(ssid)

    def set_usage_from(self, ssid: str, usage_from: str) -> None:
        """
        Set the usage-period start date for an SSID without touching any
        existing data cap. Previously this went through set_limit(ssid, 0, ...),
        silently wiping the user's cap and re-arming the 80%/100% alerts.

        Args:
            ssid (str): SSID to set the start date for.
            usage_from (str): Start date (YYYY-MM-DD).
        """

        def edit(limits: dict[str, Any]) -> None:
            info = limits.setdefault(
                ssid,
                {
                    "limit": 0,
                    "interval": "monthly",
                    "created": datetime.now().isoformat(),
                    "notified_80": False,
                    "notified_100": False,
                },
            )
            info["usage_from"] = usage_from

        self._edit_limits(edit)

    def remove_limit(self, ssid: str) -> bool:
        """
        Remove data limit for specific SSID.

        Args:
            ssid (str): SSID to remove limit for.

        Returns:
            bool: True if limit was removed, False if not found.
        """
        removed = False

        def edit(limits: dict[str, Any]) -> None:
            nonlocal removed
            removed = limits.pop(ssid, None) is not None

        self._edit_limits(edit)
        return removed
