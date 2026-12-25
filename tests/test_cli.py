import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).parent.parent))

from wifi_tracker_modules.cli import WiFiTracker


class WiFiTrackerBase(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.data_dir = Path(self.test_dir) / "data"
        self.runtime_dir = Path(self.test_dir) / "runtime"
        self.data_dir.mkdir()
        self.runtime_dir.mkdir()
        self._env_backup = {
            k: os.environ.get(k) for k in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")
        }
        os.environ["XDG_DATA_HOME"] = str(self.data_dir)
        os.environ["XDG_CACHE_HOME"] = str(Path(self.test_dir) / "cache")
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime_dir)
        self.tracker = WiFiTracker(interface="wlan0", interval=0.1)

    def tearDown(self):
        for key, val in self._env_backup.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.test_dir)

    def capture(self, fn, *args, **kwargs):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn(*args, **kwargs)
        return buf.getvalue()

    def json_capture(self, fn, *args, **kwargs):
        self.tracker._json_output = True
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                payload = fn(*args, **kwargs)
        finally:
            self.tracker._json_output = False
        return payload, buf.getvalue()


class TestSetLimit(WiFiTrackerBase):
    def test_valid_limit(self):
        out = self.capture(self.tracker.set_limit, "TestWiFi", "5GB", "monthly")
        self.assertIn("Set monthly limit", out)
        self.assertEqual(self.tracker.data_manager.limits_data["TestWiFi"]["limit"], 5 * 1024**3)

    def test_invalid_limit_format(self):
        out = self.capture(self.tracker.set_limit, "TestWiFi", "banana", "monthly")
        self.assertIn("Invalid limit format", out)
        self.assertNotIn("TestWiFi", self.tracker.data_manager.limits_data)


class TestRemoveLimit(WiFiTrackerBase):
    def test_remove_existing_limit(self):
        self.tracker.data_manager.set_limit("TestWiFi", 1024**3, "daily")
        out = self.capture(self.tracker.remove_limit, "TestWiFi")
        self.assertIn("Removed limit", out)

    def test_remove_missing_limit(self):
        out = self.capture(self.tracker.remove_limit, "Nonexistent")
        self.assertIn("No limit found", out)


class TestSetUsageFrom(WiFiTrackerBase):
    def test_relative_date(self):
        out = self.capture(self.tracker.set_usage_from, "TestWiFi", "2weeks")
        self.assertIn("✅", out)
        self.assertIn("TestWiFi", self.tracker.data_manager.limits_data)

    def test_absolute_date(self):
        out = self.capture(self.tracker.set_usage_from, "TestWiFi", "2026-01-01")
        self.assertIn("2026-01-01", out)

    def test_invalid_date(self):
        out = self.capture(self.tracker.set_usage_from, "TestWiFi", "not-a-date")
        self.assertIn("Invalid date format", out)


class TestCleanupData(WiFiTrackerBase):
    @mock.patch("wifi_tracker_modules.data_manager.DataManager.cleanup_old_data", return_value=0)
    def test_no_old_data(self, mock_cleanup):
        out = self.capture(self.tracker.cleanup_data, 90)
        self.assertIn("No old data", out)

    @mock.patch("wifi_tracker_modules.data_manager.DataManager.cleanup_old_data", return_value=5)
    @mock.patch("wifi_tracker_modules.data_manager.DataManager.save_data")
    def test_removes_old_data(self, mock_save, mock_cleanup):
        out = self.capture(self.tracker.cleanup_data, 90)
        self.assertIn("Cleaned up 5", out)
        mock_save.assert_called_once()


class TestAlertMode(WiFiTrackerBase):
    def test_show_settings(self):
        out = self.capture(self.tracker.alert_mode, ["show"])
        self.assertIn("Alert threshold", out)

    def test_missing_args(self):
        out = self.capture(self.tracker.alert_mode, [])
        self.assertIn("Usage: wifi-tracker alert", out)

    def test_invalid_threshold(self):
        out = self.capture(self.tracker.alert_mode, ["nope", "1h"])
        self.assertIn("Invalid threshold", out)

    def test_invalid_window(self):
        out = self.capture(self.tracker.alert_mode, ["5GB", "zzz"])
        self.assertIn("Invalid time window", out)

    def test_set_alert(self):
        out = self.capture(self.tracker.alert_mode, ["2GB", "1h"])
        self.assertIn("Alert set", out)
        settings = self.tracker.data_manager.get_alert_settings()
        self.assertEqual(settings["threshold_bytes"], 2 * 1024**3)


class TestStopDaemon(WiFiTrackerBase):
    @mock.patch(
        "wifi_tracker_modules.process_manager.ProcessManager.is_daemon_running",
        return_value=False,
    )
    def test_no_daemon_running(self, mock_running):
        out = self.capture(self.tracker.stop_daemon)
        self.assertIn("No daemon is currently running", out)

    @mock.patch(
        "wifi_tracker_modules.process_manager.ProcessManager.is_daemon_running",
        return_value=True,
    )
    @mock.patch(
        "wifi_tracker_modules.process_manager.ProcessManager.kill_all_instances",
        return_value=1,
    )
    def test_stops_daemon(self, mock_kill, mock_running):
        out = self.capture(self.tracker.stop_daemon)
        self.assertIn("Stopped daemon", out)


class TestTopAppsMode(WiFiTrackerBase):
    @mock.patch("wifi_tracker_modules.cli.perapp.read_snapshot", return_value=None)
    @mock.patch(
        "wifi_tracker_modules.process_manager.ProcessManager.get_top_network_apps",
        return_value=[],
    )
    def test_uses_fallback_estimates(self, mock_apps, mock_snapshot):
        out = self.capture(self.tracker.top_apps_mode)
        self.assertIn("Estimates from rchar-read_bytes", out)

    @mock.patch(
        "wifi_tracker_modules.cli.perapp.read_snapshot",
        return_value={"apps": {"firefox": {"recv": 100, "sent": 50}}},
    )
    def test_uses_conntrack_snapshot(self, mock_snapshot):
        out = self.capture(self.tracker.top_apps_mode)
        self.assertIn("root conntrack collector", out)

    @mock.patch(
        "wifi_tracker_modules.cli.perapp.read_snapshot",
        return_value={
            "apps": {
                "uv": {
                    "sent": 3000,
                    "recv": 30000,
                    "commands": {
                        "uv add": {"sent": 2000, "recv": 20000},
                        "uv sync": {"sent": 1000, "recv": 10000},
                    },
                }
            }
        },
    )
    def test_shows_command_breakdown_for_app(self, mock_snapshot):
        out = self.capture(self.tracker.top_apps_mode, "uv")
        self.assertIn("uv add", out)
        self.assertIn("uv sync", out)
        self.assertNotIn("Data from root conntrack collector", out)

    @mock.patch(
        "wifi_tracker_modules.cli.perapp.read_snapshot",
        return_value={"apps": {"firefox": {"recv": 100, "sent": 50}}},
    )
    def test_unknown_app_reports_not_found(self, mock_snapshot):
        out = self.capture(self.tracker.top_apps_mode, "uv")
        self.assertIn("not found in collector snapshot", out)

    @mock.patch(
        "wifi_tracker_modules.cli.perapp.read_snapshot",
        return_value={
            "apps": {
                "apt": {"recv": 20, "sent": 10},
                "firefox": {"recv": 9000, "sent": 1000},
                "uv": {"recv": 5000, "sent": 6000},
                "chrome": {"recv": 400, "sent": 2600},
            }
        },
    )
    def test_snapshot_sorted_by_bytes(self, mock_snapshot):
        payload = self.tracker.top_apps_mode()
        apps = payload["apps"]
        totals = [a["bytes_recv"] + a["bytes_sent"] for a in apps]
        self.assertEqual(totals, sorted(totals, reverse=True))
        self.assertEqual([a["name"] for a in apps], ["uv", "firefox", "chrome", "apt"])

    @mock.patch("wifi_tracker_modules.cli.perapp.read_snapshot", return_value=None)
    def test_app_breakdown_requires_collector(self, mock_snapshot):
        out = self.capture(self.tracker.top_apps_mode, "uv")
        self.assertIn("requires the root collector", out)


class TestPerappMode(WiFiTrackerBase):
    @mock.patch("wifi_tracker_modules.cli.perapp.is_root", return_value=True)
    @mock.patch("wifi_tracker_modules.cli.perapp.install_system_service", return_value=(True, "ok"))
    def test_install_as_root(self, mock_install, mock_root):
        out = self.capture(self.tracker.perapp_mode, "install")
        self.assertIn("ok", out)
        mock_install.assert_called_once()

    @mock.patch("wifi_tracker_modules.cli.perapp.is_root", return_value=False)
    @mock.patch("wifi_tracker_modules.cli.perapp.reexec_as_root", return_value=(False, "no"))
    def test_install_reexecs_as_root(self, mock_reexec, mock_root):
        self.capture(self.tracker.perapp_mode, "install")
        mock_reexec.assert_called_once_with("install", "wlan0")

    @mock.patch("wifi_tracker_modules.cli.perapp.is_root", return_value=True)
    @mock.patch(
        "wifi_tracker_modules.cli.perapp.collector_status",
        return_value={
            "installed": True,
            "service_active": True,
            "collector_file": "/run/wifi-tracker/per_app.json",
            "last_snapshot": "2026-01-01 00:00:00",
            "tracked_apps": 3,
            "history_days": 2,
        },
    )
    def test_status(self, mock_status, mock_root):
        out = self.capture(self.tracker.perapp_mode, "status")
        self.assertIn("Installed:      yes", out)
        self.assertIn("Tracked apps:   3", out)
        self.assertIn("History days:   2", out)


class TestNetworksMode(WiFiTrackerBase):
    def test_no_networks(self):
        out = self.capture(self.tracker.networks_mode)
        self.assertIn("No saved networks", out)


class TestBackupMode(WiFiTrackerBase):
    def test_creates_timestamped_bak(self):
        self.tracker.data_manager.update_usage("Home", 1000, 1000)
        self.tracker.data_manager.update_usage("Home", 2000, 2000)
        self.tracker.data_manager.save_data()

        out = self.capture(self.tracker.backup_mode)

        self.assertIn("Backup created", out)
        backups = list(Path(self.data_dir).rglob("wifi_usage-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertGreater(backups[0].stat().st_size, 0)
        self.assertIn(str(backups[0]), out)

    def test_backup_is_valid_sqlite_db(self):
        self.tracker.data_manager.update_usage("Home", 1000, 1000)
        self.tracker.data_manager.update_usage("Home", 2000, 2000)
        self.tracker.data_manager.save_data()
        self.tracker.backup_mode()

        import sqlite3

        backup = next(Path(self.data_dir).rglob("wifi_usage-*.bak"))
        with sqlite3.connect(str(backup)) as conn:
            rows = conn.execute("SELECT ssid FROM ssids").fetchall()
        self.assertIn(("Home",), rows)

    def test_backup_json(self):
        payload, out = self.json_capture(self.tracker.backup_mode)
        self.assertEqual(payload["ok"], True)
        self.assertIn("backup_path", payload)
        self.assertGreater(payload["size_bytes"], 0)
        data = json.loads(out)
        self.assertIn("backup_path", data)


class TestRequestShutdown(WiFiTrackerBase):
    def test_sets_running_false(self):
        self.tracker.running = True
        self.tracker._request_shutdown()
        self.assertFalse(self.tracker.running)


class TestMain(unittest.TestCase):
    """Test main() arg parsing and subcommand dispatch."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self._env_backup = {
            k: os.environ.get(k) for k in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")
        }
        os.environ["XDG_DATA_HOME"] = str(Path(self.test_dir) / "data")
        os.environ["XDG_CACHE_HOME"] = str(Path(self.test_dir) / "cache")
        os.environ["XDG_RUNTIME_DIR"] = str(Path(self.test_dir) / "runtime")

    def tearDown(self):
        for key, val in self._env_backup.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.test_dir)

    def run_main(self, args):
        from wifi_tracker_modules import cli

        buf = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["wifi-tracker"] + args),
            mock.patch.object(cli, "WiFiTracker") as mock_tracker,
            contextlib.redirect_stdout(buf),
            contextlib.suppress(SystemExit),
        ):
            cli.main()
        return mock_tracker, buf.getvalue()

    def test_no_command_prints_help(self):
        mock_tracker, out = self.run_main([])
        self.assertIn("usage:", out)
        mock_tracker.assert_not_called()

    def test_dispatch_set_limit(self):
        mock_tracker, _ = self.run_main(["limit", "HomeWiFi", "5GB", "monthly"])
        mock_tracker.return_value.set_limit.assert_called_once_with("HomeWiFi", "5GB", "monthly")

    def test_dispatch_remove_limit(self):
        mock_tracker, _ = self.run_main(["remove-limit", "HomeWiFi"])
        mock_tracker.return_value.remove_limit.assert_called_once_with("HomeWiFi")

    def test_dispatch_alias_s_resolves_to_status(self):
        mock_tracker, _ = self.run_main(["s", "--range", "7d"])
        self.assertIn("status_mode", str(mock_tracker.return_value.method_calls))

    def test_dispatch_stop(self):
        mock_tracker, _ = self.run_main(["stop"])
        mock_tracker.return_value.stop_daemon.assert_called_once_with()

    def test_dispatch_cleanup_default_days(self):
        mock_tracker, _ = self.run_main(["cleanup"])
        mock_tracker.return_value.cleanup_data.assert_called_once_with(90)

    def test_dispatch_backup(self):
        mock_tracker, _ = self.run_main(["backup"])
        mock_tracker.return_value.backup_mode.assert_called_once_with()

    def test_dispatch_perapp_status(self):
        mock_tracker, _ = self.run_main(["perapp"])
        mock_tracker.return_value.perapp_mode.assert_called_once()
        args = mock_tracker.return_value.perapp_mode.call_args[0]
        self.assertEqual(args[0], "status")

    def test_dispatch_today(self):
        mock_tracker, _ = self.run_main(["today"])
        mock_tracker.return_value.monitor.get_measurement.return_value = None
        # today without connection prints message via real code path

    def test_dispatch_top_apps_with_app(self):
        mock_tracker, _ = self.run_main(["top-apps", "uv"])
        mock_tracker.return_value.top_apps_mode.assert_called_once_with("uv", 0)

    def test_dispatch_top_apps_with_days(self):
        mock_tracker, _ = self.run_main(["top-apps", "--days", "7"])
        mock_tracker.return_value.top_apps_mode.assert_called_once_with("", 7)

    def test_dispatch_top_apps_without_app(self):
        mock_tracker, _ = self.run_main(["top-apps"])
        mock_tracker.return_value.top_apps_mode.assert_called_once_with("", 0)

    def test_dispatch_alert_json_after_subcommand(self):
        mock_tracker, out = self.run_main(["alert", "show", "--json"])
        mock_tracker.return_value.alert_mode.assert_called_once_with(["show"])
        self.assertNotIn("usage:", out)

    def test_dispatch_status_json_after_subcommand(self):
        mock_tracker, _ = self.run_main(["status", "--json"])
        self.assertIn("status_mode", str(mock_tracker.return_value.method_calls))

    def test_dispatch_status_json_before_subcommand(self):
        mock_tracker, _ = self.run_main(["--json", "status"])
        self.assertTrue(mock_tracker.return_value._json_output)
        self.assertIn("status_mode", str(mock_tracker.return_value.method_calls))


class TestJsonOutput(WiFiTrackerBase):
    def test_non_json_mode_prints_human_output(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            payload = self.tracker.networks_mode()
        self.assertEqual(payload["ok"], True)
        self.assertIn("No saved networks", buf.getvalue())

    def test_alert_show_json(self):
        payload, out = self.json_capture(self.tracker.alert_mode, ["show"])
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["action"], "show")
        data = json.loads(out)
        self.assertIn("threshold_bytes", data)
        self.assertIn("window_hours", data)

    def test_alert_set_json(self):
        payload, out = self.json_capture(self.tracker.alert_mode, ["2GB", "1h"])
        self.assertEqual(payload["ok"], True)
        self.assertEqual(json.loads(out)["threshold_bytes"], 2 * 1024**3)

    def test_networks_json_suppresses_human_output(self):
        payload, out = self.json_capture(self.tracker.networks_mode)
        self.assertEqual(payload["ok"], True)
        self.assertEqual(json.loads(out), {"ok": True, "networks": []})
        self.assertNotIn("No saved networks", out)

    def test_set_limit_invalid_json(self):
        payload, out = self.json_capture(self.tracker.set_limit, "TestWiFi", "banana", "monthly")
        self.assertEqual(payload["ok"], False)
        self.assertIn("error", json.loads(out))

    def test_remove_limit_missing_json(self):
        payload, out = self.json_capture(self.tracker.remove_limit, "Nonexistent")
        self.assertEqual(payload["ok"], False)
        self.assertNotIn("❌", out)

    def test_stop_daemon_json(self):
        payload, out = self.json_capture(self.tracker.stop_daemon)
        self.assertEqual(payload["ok"], False)
        data = json.loads(out)
        self.assertIn("message", data)

    def test_cleanup_json(self):
        payload, out = self.json_capture(self.tracker.cleanup_data, 90)
        self.assertEqual(payload["ok"], True)
        self.assertEqual(json.loads(out)["days"], 90)

    def test_today_disconnected_json(self):
        self.tracker.monitor = mock.MagicMock()
        self.tracker.monitor.get_measurement.return_value = None
        payload, out = self.json_capture(self.tracker.today_mode, "24h")
        self.assertEqual(payload["ok"], False)
        self.assertIn("error", json.loads(out))


class TestUsageFromPreservesLimit(WiFiTrackerBase):
    def test_existing_limit_survives_usage_from(self):
        self.tracker.data_manager.set_limit("TestWiFi", 5 * 1024**3, "monthly")
        self.tracker.data_manager.update_limit_status("TestWiFi", "notified_80", True)
        out = self.capture(self.tracker.set_usage_from, "TestWiFi", "2weeks")
        self.assertIn("✅", out)
        limits = self.tracker.data_manager.limits_data["TestWiFi"]
        self.assertEqual(limits["limit"], 5 * 1024**3)
        self.assertTrue(limits["notified_80"])
        self.assertIn("usage_from", limits)


class TestCleanupShutdown(WiFiTrackerBase):
    def test_cleanup_saves_even_when_running_false(self):
        self.tracker.running = False
        with (
            mock.patch.object(self.tracker.data_manager, "save_data") as mock_save,
            mock.patch.object(self.tracker.process_manager, "remove_pid_file") as mock_pid,
        ):
            self.tracker._cleanup()
        mock_save.assert_called_once()
        mock_pid.assert_called_once()

    def test_cleanup_marks_stopped(self):
        self.tracker.running = True
        with (
            mock.patch.object(self.tracker.data_manager, "save_data"),
            mock.patch.object(self.tracker.process_manager, "remove_pid_file"),
        ):
            self.tracker._cleanup()
        self.assertFalse(self.tracker.running)


class TestTodayRange(WiFiTrackerBase):
    def setUp(self):
        super().setUp()
        self.tracker.monitor = mock.MagicMock()
        self.tracker.monitor.get_measurement.return_value = {
            "ssid": "Home",
            "rx_bytes": 1000,
            "tx_bytes": 500,
            "rx_rate": 10,
            "tx_rate": 5,
        }
        self.tracker.process_manager = mock.MagicMock()
        self.tracker.process_manager.get_top_network_apps.return_value = []

    def seed_daily(self, rx, tx, offset_days=0):
        from datetime import timedelta

        date = (__import__("datetime").datetime.now() - timedelta(days=offset_days)).strftime(
            "%Y-%m-%d"
        )
        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        ssid.setdefault("daily", {})[date] = {"rx": rx, "tx": tx}

    def test_default_24h_reports_today(self):
        self.seed_daily(100, 200)
        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        ssid["total_rx"] = 100
        ssid["total_tx"] = 200
        payload = self.tracker.today_mode("24h")
        self.assertEqual(payload["range"], "Today")
        self.assertEqual(payload["usage_bytes"], 300)
        self.assertEqual(payload["total_bytes"], 300)

    def test_7d_sums_daily_records(self):
        self.seed_daily(100, 200, offset_days=0)
        self.seed_daily(500, 300, offset_days=3)
        payload = self.tracker.today_mode("7d")
        self.assertEqual(payload["range"], "7d")
        self.assertEqual(payload["usage_bytes"], 1100)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 600 / (7 * 86400))
        self.assertAlmostEqual(payload["rate_up_bytes_per_sec"], 500 / (7 * 86400))

    def test_12m_excludes_stale_records(self):
        self.seed_daily(100, 200, offset_days=0)
        self.seed_daily(9000, 9000, offset_days=380)
        payload = self.tracker.today_mode("12M")
        self.assertEqual(payload["usage_bytes"], 300)

    def test_14d_sums_daily_records(self):
        self.seed_daily(100, 200, offset_days=0)
        self.seed_daily(500, 300, offset_days=10)
        self.seed_daily(9000, 9000, offset_days=30)
        payload = self.tracker.today_mode("14d")
        self.assertEqual(payload["range"], "14d")
        self.assertEqual(payload["usage_bytes"], 1100)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 600 / (14 * 86400))
        self.assertAlmostEqual(payload["rate_up_bytes_per_sec"], 500 / (14 * 86400))

    def test_2w_sums_daily_records(self):
        self.seed_daily(100, 200, offset_days=0)
        self.seed_daily(500, 300, offset_days=12)
        payload = self.tracker.today_mode("2w")
        self.assertEqual(payload["range"], "2w")
        self.assertEqual(payload["usage_bytes"], 1100)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 600 / (14 * 86400))
        self.assertAlmostEqual(payload["rate_up_bytes_per_sec"], 500 / (14 * 86400))

    def test_14h_uses_minutely_buckets(self):
        from datetime import datetime, timedelta

        now = datetime.now()
        fresh = (now - timedelta(minutes=5)).strftime("%H:%M")
        stale = (now - timedelta(hours=20)).strftime("%H:%M")
        today = now.strftime("%Y-%m-%d")
        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        daily = ssid.setdefault("daily", {}).setdefault(today, {})
        daily["minutely"] = {fresh: 60, stale: 1000}
        payload = self.tracker.today_mode("14h")
        self.assertEqual(payload["range"], "14h")
        self.assertEqual(payload["usage_bytes"], 60)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 30 / (14 * 3600))

    def test_30m_uses_minutely_buckets(self):
        from datetime import datetime, timedelta

        now = datetime.now()
        fresh = (now - timedelta(minutes=5)).strftime("%H:%M")
        stale = (now - timedelta(hours=2)).strftime("%H:%M")
        today = now.strftime("%Y-%m-%d")
        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        daily = ssid.setdefault("daily", {}).setdefault(today, {})
        daily["minutely"] = {fresh: 60, stale: 1000}
        payload = self.tracker.today_mode("30m")
        self.assertEqual(payload["range"], "30m")
        self.assertEqual(payload["usage_bytes"], 60)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 30 / (30 * 60))

    def test_invalid_range_rejected_by_parser(self):
        from wifi_tracker_modules.cli import _range_type

        with self.assertRaises(argparse.ArgumentTypeError):
            _range_type("banana")
        with self.assertRaises(argparse.ArgumentTypeError):
            _range_type("0d")
        with self.assertRaises(argparse.ArgumentTypeError):
            _range_type("30M X")
        self.assertEqual(_range_type("14d"), "14d")
        self.assertEqual(_range_type("2w"), "2w")
        self.assertEqual(_range_type("30m"), "30m")
        self.assertEqual(_range_type("3M"), "3M")

    def test_1h_uses_minutely_buckets(self):
        from datetime import datetime, timedelta

        now = datetime.now()
        fresh = (now - timedelta(minutes=5)).strftime("%H:%M")
        stale = (now - timedelta(hours=2)).strftime("%H:%M")
        today = now.strftime("%Y-%m-%d")
        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        daily = ssid.setdefault("daily", {}).setdefault(today, {})
        daily["minutely"] = {fresh: 60, stale: 1000}
        payload = self.tracker.today_mode("1h")
        self.assertEqual(payload["range"], "1h")
        self.assertEqual(payload["usage_bytes"], 60)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 30 / 3600)

    def test_limit_percent_uses_limit_interval_not_selected_range(self):
        from datetime import datetime, timedelta

        self.seed_daily(2500, 2500)
        now = datetime.now()
        fresh = (now - timedelta(minutes=5)).strftime("%H:%M")
        ssid = self.tracker.data_manager.usage_data["Home"]
        ssid["daily"][now.strftime("%Y-%m-%d")]["minutely"] = {fresh: 100}
        self.tracker.data_manager.limits_data["Home"] = {
            "limit": 1000,
            "interval": "monthly",
        }
        payload = self.tracker.today_mode("1h")
        self.assertEqual(payload["usage_bytes"], 100)
        self.assertEqual(payload["limit_percent"], 500.0)

    def test_1h_window_crosses_midnight(self):
        from datetime import datetime as real_datetime

        class FakeDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 25, 0, 10, 0)

        ssid = self.tracker.data_manager.usage_data.setdefault("Home", {})
        ssid["daily"] = {
            "2026-12-24": {"minutely": {"23:55": 500}},
            "2026-12-25": {"minutely": {"00:05": 100}},
        }
        with mock.patch("wifi_tracker_modules.cli.datetime", FakeDateTime):
            payload = self.tracker.today_mode("1h")
        self.assertEqual(payload["usage_bytes"], 600)
        self.assertAlmostEqual(payload["rate_down_bytes_per_sec"], 300 / 3600)


class TestPollingInterval(WiFiTrackerBase):
    def test_interval_above_five_seconds_records_delta(self):
        from datetime import datetime, timedelta

        self.tracker.interval = 10.0
        self.tracker.monitor = mock.MagicMock()
        self.tracker.process_manager = mock.MagicMock()
        t0 = datetime(2026, 1, 1, 12, 0, 0)
        self.tracker.data_manager.update_usage("Home", 1000, 500, timestamp=t0)
        measurement = {
            "ssid": "Home",
            "timestamp": t0 + timedelta(seconds=10),
            "rx_bytes": 2000,
            "tx_bytes": 900,
            "rx_rate": 100.0,
            "tx_rate": 40.0,
            "gateway_ip": None,
        }
        self.tracker._monitoring_tick(measurement, "Home", set())
        ssid_data = self.tracker.data_manager.usage_data["Home"]
        self.assertEqual(ssid_data["total_rx"], 1000)
        self.assertEqual(ssid_data["total_tx"], 400)


if __name__ == "__main__":
    unittest.main()
