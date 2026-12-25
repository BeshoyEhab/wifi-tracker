#!/usr/bin/env python3
"""
Enhanced WiFi Usage Tracker - Modular Version
A comprehensive tool for monitoring WiFi usage with daemon support
"""

import argparse
import contextlib
import functools
import io
import os
import queue
import shutil
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from . import __version__

try:
    from . import perapp
    from .alert_manager import AlertManager
    from .app_manager import AppManager
    from .config import Config
    from .data_manager import DataManager, parse_range
    from .display_manager import RICH_AVAILABLE, DisplayManager
    from .network_monitor import NetworkMonitor
    from .notification_manager import Urgency, notifier
    from .process_manager import ProcessManager
except ImportError as e:
    try:
        from wifi_tracker_modules import perapp
        from wifi_tracker_modules.alert_manager import AlertManager
        from wifi_tracker_modules.app_manager import AppManager
        from wifi_tracker_modules.config import Config
        from wifi_tracker_modules.data_manager import DataManager, parse_range
        from wifi_tracker_modules.display_manager import RICH_AVAILABLE, DisplayManager
        from wifi_tracker_modules.network_monitor import NetworkMonitor
        from wifi_tracker_modules.notification_manager import Urgency, notifier
        from wifi_tracker_modules.process_manager import ProcessManager
    except ImportError:
        print(f"Error importing modules: {e}")
        print("Please ensure wifi_tracker_modules directory exists with all required modules.")
        sys.exit(1)


if RICH_AVAILABLE:
    from rich.console import Console
else:
    Console = None  # type: ignore[assignment,misc]


def json_flag(fn: Callable) -> Callable:
    """
    Decorator granting a command method JSON output support.

    The wrapped method should *return* a JSON-serializable payload (dict/list)
    in addition to printing its normal human-readable output. When the tracker
    was started with --json, the human output is suppressed and the payload is
    printed as JSON instead. In normal mode the return value is ignored.
    """

    @functools.wraps(fn)
    def wrapper(self, *args: object, **kwargs: object) -> object:
        if not getattr(self, "_json_output", False):
            return fn(self, *args, **kwargs)
        dm = getattr(self, "display_manager", None)
        old_console = getattr(dm, "console", None) if dm is not None else None
        sink = io.StringIO()
        if dm is not None:
            dm.console = Console(file=sink) if RICH_AVAILABLE else None
        try:
            with contextlib.redirect_stdout(sink):
                payload = fn(self, *args, **kwargs)
        finally:
            if dm is not None:
                dm.console = old_console
        if payload is None:
            payload = {"ok": True}
        DisplayManager.output_json(payload)
        return payload

    return wrapper


def _inject_json_flag(parser: argparse.ArgumentParser) -> None:
    """
    Add --json/-j to every (nested) subcommand so the flag works both before
    and after the subcommand name (e.g. `wifi-tracker status --json`).
    """
    seen: set[int] = set()

    def walk(p: argparse.ArgumentParser) -> None:
        for action in p._actions:  # noqa: SLF001 - argparse internals, no public API
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    if id(sub) in seen:
                        continue
                    seen.add(id(sub))
                    sub.add_argument(
                        "--json",
                        "-j",
                        action="store_true",
                        default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS,
                    )
                    walk(sub)

    walk(parser)


class WiFiTracker:
    """Main WiFi Tracker application class"""

    def __init__(self, interface: str = "", interval: float = 0.5):
        """
        Initialize the WiFi Tracker application.

        Args:
            interface (str): Network interface to monitor. Auto-detected if empty.
            interval (float): Monitoring interval in seconds.
        """
        self.interface = interface
        self.interval = interval
        self.running = False
        self.start_time = datetime.now()
        self.last_ssid: str | None = None
        self._gateway_prompted: set[tuple[str, str]] = set()
        self._gateway_threads: list[threading.Thread] = []
        # (ssid, ip, mac, vendor, choice) from prompt threads
        self._gateway_answers: queue.SimpleQueue[tuple[str, str, str | None, str | None, str]] = (
            queue.SimpleQueue()
        )
        self._last_app_check_rx: int | None = None
        self._last_app_check_tx: int | None = None
        self._json_output = False

        # Initialize modules
        self.monitor = NetworkMonitor(interface, interval)
        self.process_manager = ProcessManager("wifi-tracker")
        self.data_manager = DataManager()
        self.display_manager = DisplayManager()
        self.alert_manager = AlertManager(self.data_manager, self.process_manager)
        self.app_manager = AppManager(self.data_manager, self.process_manager, self.display_manager)

        # Update interface from monitor if auto-detected
        if not self.interface:
            self.interface = self.monitor.interface

        # Check dependencies
        if not RICH_AVAILABLE:
            print(
                "⚠️ 'rich' library not found. Installing it is recommended for a better experience."
            )
            if shutil.which("uv"):
                print("Tip: Run 'uv pip install rich' to install it.")
            else:
                print("Tip: Run 'pip install rich' to install it.")
            time.sleep(1)

    def _check_connection_change(self, current_ssid: str | None) -> None:
        if current_ssid != self.last_ssid:
            if current_ssid:
                notifier.send_notification(
                    "WiFi Connected", f"Connected to {current_ssid}", Urgency.NORMAL
                )
            elif self.last_ssid:
                notifier.send_notification(
                    "WiFi Disconnected",
                    f"Disconnected from {self.last_ssid}",
                    Urgency.NORMAL,
                )
            self.last_ssid = current_ssid

    def daemon_mode(self) -> None:
        """
        Run in daemon mode (background).

        Handles:
        1. Stopping existing instances
        2. Daemonizing the process
        3. Setting up signal handlers
        4. Starting the monitoring loop
        """
        print("🚀 Starting WiFi Tracker daemon...")

        # Kill all existing instances
        try:
            killed_count = self.process_manager.kill_all_instances()
            if killed_count > 0:
                print(f"✅ Killed {killed_count} existing instance(s)")
                time.sleep(2)

            # Double-check no instances remain
            remaining = self.process_manager.find_all_instances()
            if remaining:
                print(f"⚠️ Warning: {len(remaining)} instance(s) may still be running")
                for proc in remaining:
                    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                        proc.kill()
                time.sleep(1)

            if self.process_manager.is_daemon_running():
                print("❌ Daemon is already running!")
                return
        except Exception as e:
            print(f"❌ Error preparing daemon: {e}")
            return

        print(f"📡 Monitoring interface: {self.interface}")
        print(f"📊 Data will be saved to: {self.data_manager.db_file}")

        # Notify start
        notifier.send_notification("WiFi Tracker", "Daemon started in background", Urgency.LOW)

        # Daemonize (skip if run from systemd — it manages the process)
        if os.environ.get("INVOCATION_ID"):
            print("📦 Running under systemd, skipping daemonize...")
        else:
            print("🔄 Daemonizing process...")
            try:
                self.process_manager.daemonize()
            except Exception as e:
                print(f"❌ Failed to daemonize: {e}")
                return

        # Setup daemon environment
        self.process_manager.create_pid_file()
        self.process_manager.setup_signal_handlers(self._request_shutdown)

        # Set running flag and start monitoring
        self.running = True
        self._daemon_monitoring_loop()

    def _daemon_monitoring_loop(self) -> None:
        """Main monitoring loop for daemon mode"""
        save_interval = Config.SAVE_INTERVAL
        last_save_time = time.time()
        last_app_check_time = 0.0
        last_new_app_check_time = 0.0
        notified_high_usage: set[tuple[str, str]] = set()
        known_apps: set[str] = set()
        last_daily_summary_hour = -1

        while self.running:
            try:
                if not self.running:
                    break

                measurement = self.monitor.get_measurement()
                current_ssid = measurement.get("ssid") if measurement else None

                if not self.running:
                    break

                self._monitoring_tick(measurement, current_ssid, notified_high_usage)

                if measurement and current_ssid:
                    last_app_check_time = self._check_high_usage_periodically(
                        current_ssid,
                        notified_high_usage,
                        last_app_check_time,
                        measurement["rx_bytes"],
                        measurement["tx_bytes"],
                    )
                    now = time.time()
                    if now - last_new_app_check_time >= Config.NEW_APP_CHECK_INTERVAL:
                        self.app_manager.check_new_apps(current_ssid, known_apps)
                        last_new_app_check_time = now

                    now_hour = datetime.now().hour
                    if now_hour == 0 and last_daily_summary_hour != 0:
                        self.alert_manager.send_daily_summary(current_ssid, self.display_manager)
                    last_daily_summary_hour = now_hour

                current_time = time.time()
                if current_time - last_save_time >= save_interval:
                    self.data_manager.save_data()
                    self.data_manager.refresh_limits()
                    last_save_time = current_time
                    if current_ssid:
                        self.app_manager.enforce_kill_list(current_ssid)

                self._interruptible_sleep(self.interval)

            except KeyboardInterrupt:
                break
            except Exception as e:
                self.process_manager._log_error(f"Error in monitoring loop: {e}")
                self._interruptible_sleep(1)

        self._cleanup()

    def _monitoring_tick(
        self,
        measurement: dict | None,
        current_ssid: str | None,
        notified_high_usage: set[tuple[str, str]],
    ) -> None:
        """Single iteration of the monitoring loop (shared by daemon and watch mode)."""
        self._check_connection_change(current_ssid)
        self._apply_gateway_answers()

        if measurement and current_ssid:
            self._check_gateway(current_ssid, measurement)

            self.data_manager.update_usage(
                current_ssid,
                measurement["rx_bytes"],
                measurement["tx_bytes"],
                measurement["timestamp"],
                measurement["rx_rate"],
                measurement["tx_rate"],
                measurement.get("gateway_ip"),
                max_gap_seconds=max(5.0, self.interval * 2.0),
            )

            current_usage = self.alert_manager.get_current_period_usage(
                current_ssid, self.display_manager
            )
            self.alert_manager.check_limits(current_ssid, current_usage)

    def _check_high_usage_periodically(
        self,
        current_ssid: str,
        notified_high_usage: set,
        last_check_time: float,
        rx_bytes: int | None = None,
        tx_bytes: int | None = None,
        interval: float = 60,
    ) -> float:
        """Check high-usage apps if enough time has passed. Returns updated last_check_time."""
        now = time.time()
        if now - last_check_time >= interval:
            real_rx_delta = None
            real_tx_delta = None
            if rx_bytes is not None and tx_bytes is not None:
                last_rx = self._last_app_check_rx
                last_tx = self._last_app_check_tx
                if last_rx is not None and last_tx is not None:
                    real_rx_delta = max(0, rx_bytes - last_rx)
                    real_tx_delta = max(0, tx_bytes - last_tx)
                self._last_app_check_rx = rx_bytes
                self._last_app_check_tx = tx_bytes
            self.app_manager.check_high_usage_apps(
                current_ssid,
                notified_high_usage,
                real_rx_delta=real_rx_delta,
                real_tx_delta=real_tx_delta,
            )
            return now
        return last_check_time

    def _check_gateway(self, ssid: str, measurement: dict) -> None:
        """Verify gateway is legitimate. Prompt user if unknown."""
        gateway_ip = measurement.get("gateway_ip")
        gateway_mac = measurement.get("gateway_mac")
        vendor = measurement.get("vendor")

        if not gateway_ip:
            return

        # Skip if already known safe
        if self.data_manager.is_known_gateway(ssid, gateway_ip, gateway_mac):
            return

        # Skip if blocked (notifications suppressed)
        if self.data_manager.is_blocked_gateway(ssid, gateway_ip, gateway_mac):
            return

        # Don't re-prompt for the same gateway in this session
        key = (ssid, gateway_ip)
        if key in self._gateway_prompted:
            return
        self._gateway_prompted.add(key)

        # The prompt can wait up to a minute, so ask from a thread: blocking the
        # monitoring loop would lose the traffic that passes meanwhile.
        def ask() -> None:
            try:
                choice = notifier.ask_gateway_trust(
                    ssid, gateway_ip, gateway_mac or "", vendor or ""
                )
            except Exception as e:
                self.process_manager._log_error(f"Gateway prompt failed: {e}")
                choice = "ignored"
            self._gateway_answers.put((ssid, gateway_ip, gateway_mac, vendor, choice))

        thread = threading.Thread(target=ask, name="gateway-prompt", daemon=True)
        self._gateway_threads.append(thread)
        thread.start()

    def _apply_gateway_answers(self) -> None:
        """Store finished gateway prompts (SQLite must stay on the loop's thread)."""
        self._gateway_threads = [t for t in self._gateway_threads if t.is_alive()]
        while True:
            try:
                ssid, ip, mac, vendor, choice = self._gateway_answers.get_nowait()
            except queue.Empty:
                return
            if choice.lower() == "trust":
                self.data_manager.add_known_gateway(ssid, ip, mac, vendor)
                self._log_info(f"User trusted gateway {ip} ({mac}) on {ssid}")
            elif choice.lower() == "block":
                self.data_manager.add_blocked_gateway(ssid, ip, mac, vendor)
                self._log_info(f"User blocked gateway {ip} ({mac}) on {ssid}")
            else:
                self._log_info(
                    f"Unknown gateway {ip} ({mac}) [{vendor}] on {ssid} - notification sent"
                )

    def watch_mode(self) -> None:
        """Run in watch mode (interactive display)"""
        if RICH_AVAILABLE:
            from rich.live import Live

        print("Starting watch mode...")
        print("Press Ctrl+C to exit")
        time.sleep(1)

        self.running = True
        last_save_time = time.time()
        save_interval = Config.SAVE_INTERVAL
        update_count = 0
        last_app_check_time = 0.0
        notified_high_usage: set[tuple[str, str]] = set()
        current_pid = self.process_manager.get_process_info()["current_pid"]

        context = Live(auto_refresh=False) if RICH_AVAILABLE else open(os.devnull, "w")  # noqa: SIM115

        try:
            with context as live:
                while self.running:
                    current_time = datetime.now()
                    uptime = current_time - self.start_time
                    update_count += 1

                    measurement = self.monitor.get_measurement()
                    current_ssid = measurement.get("ssid") if measurement else None

                    self._monitoring_tick(measurement, current_ssid, notified_high_usage)

                    if measurement and current_ssid:
                        last_app_check_time = self._check_high_usage_periodically(
                            current_ssid,
                            notified_high_usage,
                            last_app_check_time,
                            measurement["rx_bytes"],
                            measurement["tx_bytes"],
                        )

                    ssid_data = (
                        self.data_manager.usage_data.get(current_ssid, {}) if current_ssid else {}
                    )
                    rx_rate = measurement.get("rx_rate", 0) if measurement else 0
                    tx_rate = measurement.get("tx_rate", 0) if measurement else 0

                    session_rx, session_tx = 0, 0
                    if measurement and current_ssid:
                        session_rx, session_tx = self.data_manager.get_session_usage(
                            current_ssid,
                            measurement["rx_bytes"],
                            measurement["tx_bytes"],
                        )

                    if RICH_AVAILABLE:
                        layout = self.display_manager.create_layout(
                            self.interface,
                            current_pid,
                            current_time,
                            uptime,
                            update_count,
                            current_ssid,
                            ssid_data,
                            rx_rate,
                            tx_rate,
                            self.data_manager.limits_data,
                            session_rx,
                            session_tx,
                        )
                        live.update(layout, refresh=True)  # type: ignore[union-attr]
                    else:
                        display_content = self.display_manager.build_watch_display(
                            self.interface,
                            current_pid,
                            current_time,
                            uptime,
                            update_count,
                            current_ssid,
                            last_save_time,
                            ssid_data,
                            rx_rate,
                            tx_rate,
                            self.data_manager.limits_data,
                            self.interval,
                            session_rx,
                            session_tx,
                        )
                        self.display_manager.clear_screen()
                        print(display_content)

                    current_timestamp = time.time()
                    if current_timestamp - last_save_time >= save_interval:
                        self.data_manager.save_data()
                        self.data_manager.refresh_limits()
                        last_save_time = current_timestamp

                    time.sleep(self.interval)

        except KeyboardInterrupt:
            print("\n👋 Exiting watch mode...")
            self.running = False
            self._cleanup()
        finally:
            if not RICH_AVAILABLE:
                with contextlib.suppress(Exception):
                    context.close()  # type: ignore[union-attr]

    # Reuse existing methods for stats, cleaning, etc.
    # Note: status_mode and status_all_mode use display_manager.print_detailed_stats which we updated

    @json_flag
    def status_mode(
        self,
        custom_start_date: datetime | None = None,
        custom_end_date: datetime | None = None,
    ) -> dict:
        """Show current status and statistics"""
        # Logic remains mostly same, just delegating to improved display manager
        try:
            self.data_manager.load_data()
            current_measurement = self.monitor.get_measurement()
            current_ssid = current_measurement.get("ssid") if current_measurement else None

            if current_measurement and current_ssid:
                self.data_manager.update_usage(
                    current_ssid,
                    current_measurement.get("rx_bytes", 0),
                    current_measurement.get("tx_bytes", 0),
                    current_measurement.get("timestamp", datetime.now()),
                    current_measurement.get("rx_rate", 0),
                    current_measurement.get("tx_rate", 0),
                    current_measurement.get("gateway_ip"),
                    max_gap_seconds=max(5.0, self.interval * 2.0),
                )

            if (
                not custom_start_date
                and current_ssid
                and current_ssid in self.data_manager.limits_data
            ):
                usage_from_str = self.data_manager.limits_data[current_ssid].get("usage_from")
                if usage_from_str:
                    custom_start_date = datetime.strptime(usage_from_str, "%Y-%m-%d")

            payload = self.display_manager.format_stats_json(
                self.data_manager.usage_data,
                self.data_manager.limits_data,
                current_ssid,
                custom_start_date=custom_start_date,
                custom_end_date=custom_end_date,
            )

            self.display_manager.print_detailed_stats(
                self.data_manager.usage_data,
                self.data_manager.limits_data,
                current_ssid,
                current_measurement,
                custom_start_date,
                custom_end_date,
            )

            # Print process info (could be moved to display manager too, but fine here)
            process_info = self.process_manager.get_process_info()

            # Check for systemd
            systemd_status = (
                "Installed" if self.process_manager.is_systemd_installed() else "Not Installed"
            )

            print("\n🔧 Process Information:")
            print(f"Current PID: {process_info['current_pid']}")
            print(f"Daemon running: {'Yes' if process_info['daemon_running'] else 'No'}")
            print(f"Systemd Service: {systemd_status}")
            print(f"Total instances: {process_info['total_instances']}")
            if not process_info["daemon_running"]:
                if self.display_manager.console:
                    self.display_manager.console.print(
                        "\n[yellow]⚠ Daemon not running — live rates unavailable. Start with: wifi-tracker daemon[/]"
                    )
                else:
                    print(
                        "\n⚠ Daemon not running — live rates unavailable. Start with: wifi-tracker daemon"
                    )
            return payload
        except Exception as e:
            print(f"❌ Error displaying status: {e}")
            return {"ok": False, "error": str(e)}

    @json_flag
    def status_all_mode(
        self,
        custom_start_date: datetime | None = None,
        custom_end_date: datetime | None = None,
    ) -> dict:
        """Show detailed statistics for all SSIDs"""
        payload = self.display_manager.format_stats_json(
            self.data_manager.usage_data,
            self.data_manager.limits_data,
            custom_start_date=custom_start_date,
            custom_end_date=custom_end_date,
        )
        self.display_manager.print_detailed_stats(
            self.data_manager.usage_data,
            self.data_manager.limits_data,
            custom_start_date=custom_start_date,
            custom_end_date=custom_end_date,
        )
        return payload

    @json_flag
    def top_apps_mode(self, app_name: str = "", days: int = 0) -> dict:
        """Show top applications, or the command breakdown for one app."""
        try:
            if days > 0:
                return self._top_apps_history(app_name, days)
            ssid = self.monitor.get_current_ssid()
            snapshot = perapp.read_snapshot()
            if snapshot and app_name:
                payload = {
                    "mode": "snapshot",
                    "app": app_name,
                    "commands": (snapshot.get("apps", {}).get(app_name, {}) or {}).get(
                        "commands", {}
                    ),
                }
                match = self._show_app_commands(snapshot, app_name)
                if match is not None:
                    payload["app"] = match
                    payload["commands"] = (snapshot.get("apps", {}).get(match, {}) or {}).get(
                        "commands", {}
                    )
                return payload
            if app_name and not snapshot:
                print(
                    "No collector snapshot available — command breakdown requires the "
                    "root collector: wifi-tracker perapp install"
                )
                return {"ok": False, "error": "collector snapshot unavailable"}
            if snapshot:
                apps = [
                    {
                        "pid": "n/a",
                        "user": "root collector",
                        "name": name,
                        "bytes_recv": counts.get("recv", 0),
                        "bytes_sent": counts.get("sent", 0),
                        "remote_addrs": [],
                    }
                    for name, counts in snapshot.get("apps", {}).items()
                ]
                apps.sort(key=lambda a: a["bytes_recv"] + a["bytes_sent"], reverse=True)
                apps = apps[:10]
                self.display_manager.print_top_network_apps(apps, show_note=False)
                if self.display_manager.console:
                    self.display_manager.console.print(
                        "  [dim]Data from root conntrack collector (accurate). "
                        "Use: wifi-tracker top-apps <app> for command breakdown.[/dim]"
                    )
                payload = {"mode": "snapshot", "source": "conntrack", "apps": apps}
            else:
                top_apps = self.process_manager.get_top_network_apps(limit=10, ssid=ssid)
                self.display_manager.print_top_network_apps(top_apps)
                if self.display_manager.console:
                    self.display_manager.console.print(
                        "  [dim]Estimates from rchar-read_bytes. Install the root collector "
                        "for accuracy: wifi-tracker perapp install[/dim]"
                    )
                payload = {"mode": "snapshot", "source": "estimate", "apps": top_apps}
            if not self.process_manager.is_daemon_running():
                if self.display_manager.console:
                    self.display_manager.console.print(
                        "  [yellow]⚠ Daemon not running — showing snapshot only. Start with: wifi-tracker daemon[/]"
                    )
                else:
                    print(
                        "  ⚠ Daemon not running — showing snapshot only. Start with: wifi-tracker daemon"
                    )
            return payload
        except Exception as e:
            print(f"❌ Error getting top apps: {e}")
            return {"ok": False, "error": str(e)}

    def _top_apps_history(self, app_name: str, days: int) -> dict:
        """Show top apps over the last N days, or one app's daily breakdown."""
        history = perapp.read_history(days=days)
        if history is None:
            print(
                "No per-app history available yet. Install the root collector so it "
                "can record daily usage: wifi-tracker perapp install"
            )
            return {"ok": False, "error": "no per-app history available"}

        if app_name:
            match = next(
                (n for apps in history.values() for n in apps if n.lower() == app_name.lower()),
                None,
            )
            if match is None:
                print(f"App '{app_name}' not found in per-app history.")
                return {"ok": False, "error": f"app '{app_name}' not found in history"}
            rows = []
            for day in sorted(history):
                counts = history[day].get(match)
                if counts:
                    rows.append((day, counts.get("recv", 0), counts.get("sent", 0)))
            self.display_manager.print_app_daily_usage(match, rows, days)
            daily = [
                {
                    "date": day,
                    "recv_bytes": recv,
                    "sent_bytes": sent,
                    "total_bytes": recv + sent,
                }
                for day, recv, sent in rows
            ]
            return {"mode": "history", "days": days, "app": match, "daily": daily}

        totals: dict[str, list[int]] = {}
        for day_apps in history.values():
            for name, counts in day_apps.items():
                total = totals.setdefault(name, [0, 0])
                total[0] += counts.get("sent", 0)
                total[1] += counts.get("recv", 0)

        apps = [
            {
                "pid": "n/a",
                "user": "root collector",
                "name": name,
                "bytes_recv": total[1],
                "bytes_sent": total[0],
                "bytes_total": total[0] + total[1],
                "remote_addrs": [],
            }
            for name, total in sorted(totals.items(), key=lambda i: -(i[1][0] + i[1][1]))
        ][:10]
        if not apps:
            print(f"No per-app usage recorded in the last {days} day(s).")
            return {"ok": False, "error": f"nothing recorded in the last {days} day(s)"}
        self.display_manager.print_top_network_apps(apps, show_note=False)
        if self.display_manager.console:
            self.display_manager.console.print(
                f"  [dim]Last {days} day(s) from the persistent collector history. "
                f"Use: wifi-tracker top-apps <app> --days {days} for a daily breakdown.[/dim]"
            )
        return {"mode": "history", "days": days, "apps": apps}

    def _show_app_commands(self, snapshot: dict, app_name: str) -> str | None:
        """Print the command breakdown for one app from a collector snapshot."""
        apps = snapshot.get("apps", {})
        match = next((n for n in apps if n == app_name), None)
        if match is None:
            match = next(
                (n for n in apps if n.lower() == app_name.lower()),
                None,
            )
        if match is None:
            print(f"App '{app_name}' not found in collector snapshot.")
            return None
        commands = apps[match].get("commands") or {}
        if not commands:
            print(
                f"No command breakdown for '{match}' yet — restart the collector to start "
                "recording per-command usage."
            )
            return match
        self.display_manager.print_app_commands(match, commands)
        return match

    @json_flag
    def perapp_mode(self, action: str) -> dict:
        """Handle the perapp subcommand (accurate per-app collector)."""
        if action in ("install", "remove") and not perapp.is_root():
            iface = getattr(self, "_perapp_interface", "")
            if not iface:
                iface = self.monitor.interface or ""
            perapp.reexec_as_root(action, iface or None)
            return {"ok": True}
        if action == "install":
            iface = getattr(self, "_perapp_interface", "")
            if not iface:
                iface = self.monitor.interface or ""
            ok, msg = perapp.install_system_service(interface=iface)
            print(f"{'✅' if ok else '❌'} {msg}")
            return {"ok": ok, "action": "install", "message": msg}
        if action == "remove":
            ok, msg = perapp.remove_system_service()
            print(f"{'✅' if ok else '❌'} {msg}")
            return {"ok": ok, "action": "remove", "message": msg}

        status = perapp.collector_status()
        print(f"Installed:      {'yes' if status['installed'] else 'no'}")
        print(f"Service active: {status['service_active']}")
        print(f"Collector file: {status['collector_file'] or 'not installed'}")
        print(f"Last snapshot:  {status['last_snapshot'] or 'never'}")
        print(f"Tracked apps:   {status['tracked_apps']}")
        print(f"History days:   {status['history_days']}")
        if not status["installed"]:
            print("Run: wifi-tracker perapp install")
        return status

    @json_flag
    def stop_daemon(self) -> dict:
        """Stop daemon mode"""
        if not self.process_manager.is_daemon_running():
            print("❌ No daemon is currently running")
            return {"ok": False, "killed": 0, "message": "no daemon running"}

        killed_count = self.process_manager.kill_all_instances()
        if killed_count > 0:
            print(f"✅ Stopped daemon (killed {killed_count} instance(s))")
            notifier.send_notification("WiFi Tracker", "Daemon stopped", Urgency.LOW)
            return {"ok": True, "killed": killed_count, "message": "daemon stopped"}
        print("❌ Failed to stop daemon")
        return {"ok": False, "killed": 0, "message": "failed to stop daemon"}

    @json_flag
    def set_limit(self, ssid: str, limit: str, interval: str = "monthly") -> dict:
        """Set data limit for SSID"""
        limit_bytes = AlertManager.parse_size(limit)
        if limit_bytes is None:
            print(f"Invalid limit format: {limit}")
            print("Use format like: 1GB, 500MB, 1024KB, or raw bytes")
            return {"ok": False, "error": f"invalid limit format: {limit}"}

        self.data_manager.set_limit(ssid, limit_bytes, interval)
        print(
            f"Set {interval} limit for '{ssid}': {self.display_manager.format_bytes(limit_bytes)}"
        )
        return {
            "ok": True,
            "ssid": ssid,
            "limit_bytes": limit_bytes,
            "limit_human": self.display_manager.format_bytes(limit_bytes),
            "interval": interval,
        }

    @json_flag
    def remove_limit(self, ssid: str) -> dict:
        """Remove data limit for SSID"""
        if self.data_manager.remove_limit(ssid):
            print(f"✅ Removed limit for '{ssid}'")
            return {"ok": True, "ssid": ssid, "message": "removed"}
        print(f"❌ No limit found for '{ssid}'")
        return {"ok": False, "ssid": ssid, "message": "no limit found"}

    @json_flag
    def set_usage_from(self, ssid: str, date: str) -> dict:
        """Set custom start date for usage calculation for SSID"""
        import re

        date_lower = date.lower()

        match = re.match(r"^(\d+)\s*(weeks?|months?|days?)$", date_lower)
        if match:
            num = int(match.group(1))
            unit = match.group(2)
            if unit.startswith("week"):
                start_date = datetime.now() - timedelta(weeks=num)
            elif unit.startswith("month"):
                start_date = datetime.now() - timedelta(days=num * 30)
            elif unit.startswith("day"):
                start_date = datetime.now() - timedelta(days=num)
            date_str = start_date.strftime("%Y-%m-%d")
        else:
            try:
                datetime.strptime(date, "%Y-%m-%d")
                date_str = date
            except ValueError:
                print(
                    f"❌ Invalid date format: {date}. Use YYYY-MM-DD or relative like 2weeks, 1month, 14days"
                )
                return {"ok": False, "error": f"invalid date format: {date}"}

        self.data_manager.set_usage_from(ssid, date_str)
        print(f"✅ Set usage start date for '{ssid}' to {date_str} (relative: {date})")
        return {"ok": True, "ssid": ssid, "usage_from": date_str}

    @json_flag
    def cleanup_data(self, days: int = 30) -> dict:
        """Clean up old data"""
        removed_count = self.data_manager.cleanup_old_data(days)
        self.data_manager.save_data()  # Persist the last_cleanup timestamp
        if removed_count > 0:
            print(f"✅ Cleaned up {removed_count} old daily records (older than {days} days)")
        else:
            print(f"ℹ️ No old data to clean up (older than {days} days)")
        return {"ok": True, "removed_records": removed_count, "days": days}

    @json_flag
    def backup_mode(self) -> dict:
        """Create a timestamped backup of the usage database."""
        backup_path = self.data_manager.backup()
        size = backup_path.stat().st_size
        print(f"✅ Backup created: {backup_path} ({self.display_manager.format_bytes(size)})")
        return {"ok": True, "backup_path": str(backup_path), "size_bytes": size}

    @json_flag
    def install_service(self) -> dict:
        """Install systemd service"""
        exe_path = str(Path(sys.argv[0]).resolve())
        # If running via pipx or normal python script, execution path might vary
        # Using sys.argv[0] is generally safe for finding the startup command
        self.process_manager.install_systemd_service(exe_path)
        return {"ok": True, "message": "systemd service installed"}

    @json_flag
    def remove_service(self) -> dict:
        """Remove systemd service"""
        self.process_manager.remove_systemd_service()
        return {"ok": True, "message": "systemd service removed"}

    @json_flag
    def networks_mode(self) -> dict:
        """Show saved networks with gateway IPs"""
        networks = self.data_manager.get_networks()
        if not networks:
            print("No saved networks.")
            return {"ok": True, "networks": []}

        payload = []
        for net in sorted(networks, key=lambda x: x.get("last_seen") or "", reverse=True):
            payload.append(
                {
                    "ssid": net["ssid"],
                    "gateway_ip": net.get("gateway_ip"),
                    "total_rx": net.get("total_rx", 0),
                    "total_tx": net.get("total_tx", 0),
                    "total_bytes": net.get("total_rx", 0) + net.get("total_tx", 0),
                    "last_seen": net.get("last_seen"),
                }
            )

        if RICH_AVAILABLE:
            from rich.box import ROUNDED
            from rich.table import Table

            table = Table(title="Saved Networks", box=ROUNDED, expand=True)
            table.add_column("SSID", style="bold cyan")
            table.add_column("Gateway IP", style="yellow")
            table.add_column("Total Usage", justify="right")
            table.add_column("Last Seen", style="dim")

            for net in payload:
                total = net["total_bytes"]
                gw = net.get("gateway_ip") or "N/A"
                last = net.get("last_seen", "Unknown")
                if isinstance(last, str) and len(last) > 16:
                    last = last[:16]
                table.add_row(net["ssid"], gw, self.display_manager.format_bytes(total), last)

            self.display_manager.console.print(table)
        else:
            for net in payload:
                total = net["total_bytes"]
                gw = net.get("gateway_ip") or "N/A"
                print(f"{net['ssid']}\t{gw}\t{total} bytes")

        return {"ok": True, "networks": payload}

    @json_flag
    def alert_mode(self, args: list) -> dict:
        """Configure or show high-usage alert settings."""
        if len(args) == 1 and args[0] == "show":
            settings = self.data_manager.get_alert_settings()
            threshold = settings["threshold_bytes"]
            window = settings["window_hours"]
            print(f"Alert threshold: {self.display_manager.format_bytes(threshold)}")
            print(f"Time window: {AlertManager.format_window(window)}")
            return {
                "ok": True,
                "action": "show",
                "threshold_bytes": threshold,
                "threshold_human": self.display_manager.format_bytes(threshold),
                "window_hours": window,
                "window_human": AlertManager.format_window(window),
            }

        if len(args) != 2:
            print("Usage: wifi-tracker alert <threshold> <window>")
            print("  Examples:")
            print("    wifi-tracker alert 5G 1h")
            print("    wifi-tracker alert 500M 30m")
            print("    wifi-tracker alert 2G 2d")
            print("    wifi-tracker alert show")
            return {
                "ok": False,
                "error": "usage: wifi-tracker alert <threshold> <window>",
            }

        threshold_bytes = AlertManager.parse_size(args[0])
        if threshold_bytes is None:
            print(f"Invalid threshold: {args[0]}")
            return {"ok": False, "error": f"invalid threshold: {args[0]}"}

        window_hours = AlertManager.parse_window(args[1])
        if window_hours is None or window_hours < 1 / 60:
            print(f"Invalid time window: {args[1]}")
            return {"ok": False, "error": f"invalid time window: {args[1]}"}

        self.data_manager.set_alert_settings(
            threshold_bytes=threshold_bytes,
            window_hours=window_hours,
        )
        print(
            f"Alert set: {self.display_manager.format_bytes(threshold_bytes)} in {AlertManager.format_window(window_hours)}"
        )
        return {
            "ok": True,
            "action": "set",
            "threshold_bytes": threshold_bytes,
            "window_hours": window_hours,
        }

    @json_flag
    def today_mode(self, range_str: str = "24h") -> dict:
        """Quick one-line status: window usage, mean rate, limit %, top app."""
        range_str = range_str or "24h"
        measurement = self.monitor.get_measurement()
        current_ssid = measurement.get("ssid") if measurement else None
        if not current_ssid:
            print("Not connected to any network.")
            return {"ok": False, "error": "not connected"}

        ssid_data = self.data_manager.usage_data.get(current_ssid, {})
        now = datetime.now()
        window_rx, window_tx, label, elapsed = self._window_usage(ssid_data, range_str, now)
        window_usage = window_rx + window_tx
        total = ssid_data.get("total_rx", 0) + ssid_data.get("total_tx", 0)
        rate_down = window_rx / elapsed if elapsed > 0 else 0.0
        rate_up = window_tx / elapsed if elapsed > 0 else 0.0
        limit_info = self.data_manager.limits_data.get(current_ssid, {})
        limit = limit_info.get("limit", 0)
        limit_usage = None
        if limit > 0:
            usage_from = limit_info.get("usage_from")
            limit_start = datetime.strptime(usage_from, "%Y-%m-%d") if usage_from else None
            limit_usage = self.display_manager._calculate_period_usage(
                ssid_data, limit_info.get("interval", "monthly"), limit_start, None
            )
        top_app = ""
        try:
            apps = self.process_manager.get_top_network_apps(limit=1)
            if apps:
                top_app = apps[0].get("name", "")
        except Exception:
            pass

        payload = self.display_manager.format_status_json(
            current_ssid,
            window_usage,
            total,
            rate_up,
            rate_down,
            limit,
            top_app,
            range_label=label,
            limit_usage=limit_usage,
        )
        self.display_manager.print_quick_status(
            current_ssid,
            window_usage,
            total,
            rate_up,
            rate_down,
            limit,
            top_app,
            label,
            limit_usage=limit_usage,
        )
        return payload

    def _window_usage(
        self, ssid_data: dict, range_str: str, now: datetime
    ) -> tuple[int, int, str, float]:
        """Compute (rx, tx) bytes for a window plus a range label and the elapsed
        seconds used to derive mean rates.

        Supports arbitrary --range durations: Nm (minutes), Nh (minutely buckets
        for N<24, daily records for N>=24), Nd, Nw, and NM (months, daily
        records). 1h uses today's minute buckets, and 24h (the default) reports
        today's usage.
        """
        daily = ssid_data.get("daily", {})
        if range_str == "24h" or range_str in ("", "today"):
            today_data = daily.get(now.strftime("%Y-%m-%d"), {})
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            elapsed = max(1.0, (now - midnight).total_seconds())
            return today_data.get("rx", 0), today_data.get("tx", 0), "Today", elapsed

        parsed = parse_range(range_str)
        if not parsed:
            days = 1
        else:
            unit, count = parsed
            if unit == "m":
                if count < 1440:
                    rx, tx, _ = self._minutely_window(daily, now, count)
                    return rx, tx, range_str, float(count * 60)
                days = (count + 1439) // 1440
            elif unit == "h":
                if count < 24:
                    rx, tx, elapsed = self._minutely_window(daily, now, count * 60)
                    return rx, tx, range_str, float(count * 3600)
                days = (count + 23) // 24
            elif unit == "w":
                days = count * 7
            elif unit == "M":
                days = count * 30
            else:
                days = count

        start = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        rx = tx = 0
        for date, day_data in daily.items():
            if isinstance(day_data, dict) and date >= start:
                rx += day_data.get("rx", 0)
                tx += day_data.get("tx", 0)
        return rx, tx, range_str, float(days * 86400)

    def _minutely_window(self, daily: dict, now: datetime, minutes: int) -> tuple[int, int, float]:
        """Sum minutely buckets over the last N minutes, split evenly rx/tx."""
        rx = tx = 0
        ts = now - timedelta(minutes=minutes)
        while ts <= now:
            day_key = ts.strftime("%Y-%m-%d")
            minute_key = ts.strftime("%H:%M")
            val = daily.get(day_key, {}).get("minutely", {}).get(minute_key, 0)
            rx += val // 2
            tx += val - val // 2
            ts += timedelta(minutes=1)
        return rx, tx, float(minutes * 60)

    @json_flag
    def graph_mode(self, ssid: str | None = None, range_str: str = "24h") -> dict:
        """Show an ASCII usage graph, or JSON data points with --json."""
        target_ssid = ssid
        if not target_ssid:
            measurement = self.monitor.get_measurement()
            target_ssid = measurement.get("ssid") if measurement else None
        if not target_ssid:
            print("Not connected to any network. Usage: wifi-tracker graph SSID")
            return {"ok": False, "error": "not connected"}

        self.data_manager.load_data()
        hourly = self.data_manager.get_usage_for_graph(target_ssid, range_str)
        payload = {
            "ok": True,
            "ssid": target_ssid,
            "range": range_str,
            "data": [{"label": label, "bytes": bytes_used} for label, bytes_used in hourly],
        }
        self.display_manager.print_ascii_graph(hourly, target_ssid, range_label=range_str)
        if not self.process_manager.is_daemon_running():
            if self.display_manager.console:
                self.display_manager.console.print(
                    "  [yellow]⚠ Daemon not running — data may be incomplete, start with: wifi-tracker daemon[/]"
                )
            else:
                print(
                    "  ⚠ Daemon not running — data may be incomplete, start with: wifi-tracker daemon"
                )
        return payload

    @json_flag
    def mark_safe(self, ssid: str, app_name: str, always: bool = False) -> dict:
        """Mark an app as safe (won't alert/kill)."""
        self.data_manager.mark_app_safe(ssid, app_name, always)
        mode = "always" if always else "once"
        print(f"✓ Marked '{app_name}' as safe ({mode}) on {ssid}")
        return {"ok": True, "ssid": ssid, "app": app_name, "mode": mode}

    @json_flag
    def kill_app(self, ssid: str, app_name: str, always: bool = False) -> dict:
        """Kill an app now and optionally auto-kill on future limit breaches."""
        killed = self.data_manager.kill_app(app_name)
        if killed:
            print(f"✓ Killed {killed} process(es) named '{app_name}'")
        else:
            print(f"No running processes found for '{app_name}'")
        if always:
            self.data_manager.mark_app_kill(ssid, app_name, always=True)
            print(f"✓ Will auto-kill '{app_name}' whenever the limit is reached on {ssid}")
        return {"ok": True, "ssid": ssid, "app": app_name, "killed": killed, "auto_kill": always}

    @json_flag
    def safe_apps_mode(self, ssid_filter: str = "") -> dict:
        """List apps marked safe (once or always)."""
        networks: list[dict] = []
        for ssid, data in self.data_manager.usage_data.items():
            if ssid_filter and ssid != ssid_filter:
                continue
            all_safe = list(data.get("safe_apps", []))
            onetime = data.get("safe_apps_onetime", [])
            if all_safe or onetime:
                print(f"\n{ssid}:")
                for app in all_safe:
                    print(f"  {app} (always)")
                for app in onetime:
                    print(f"  {app} (once)")
                networks.append(
                    {
                        "ssid": ssid,
                        "apps": [{"name": a, "mode": "always"} for a in all_safe]
                        + [{"name": a, "mode": "once"} for a in onetime],
                    }
                )
        if not networks:
            print("No safe apps configured.")
        return {"ok": True, "networks": networks}

    @json_flag
    def kill_list_mode(self, ssid_filter: str = "") -> dict:
        """List apps marked for auto-kill."""
        networks: list[dict] = []
        for ssid, data in self.data_manager.usage_data.items():
            if ssid_filter and ssid != ssid_filter:
                continue
            all_kill = list(data.get("kill_apps", []))
            onetime = data.get("kill_apps_onetime", [])
            if all_kill or onetime:
                print(f"\n{ssid}:")
                for app in all_kill:
                    print(f"  {app} (always)")
                for app in onetime:
                    print(f"  {app} (once)")
                networks.append(
                    {
                        "ssid": ssid,
                        "apps": [{"name": a, "mode": "always"} for a in all_kill]
                        + [{"name": a, "mode": "once"} for a in onetime],
                    }
                )
        if not networks:
            print("No apps marked for auto-kill.")
        return {"ok": True, "networks": networks}

    @json_flag
    def trusted_gateways_mode(self, ssid_filter: str = "") -> dict:
        """List trusted gateways."""
        networks: list[dict] = []
        for ssid, data in self.data_manager.usage_data.items():
            if ssid_filter and ssid != ssid_filter:
                continue
            gateways = data.get("known_gateways", [])
            if gateways:
                print(f"\n{ssid}:")
                for gw in gateways:
                    vendor = gw.get("vendor") or ""
                    mac = gw.get("mac") or ""
                    ip = gw.get("ip", "")
                    if vendor:
                        print(f"  {ip} ({mac}) [{vendor}]" if mac else f"  {ip} [{vendor}]")
                    else:
                        print(f"  {ip} ({mac})" if mac else f"  {ip}")
                networks.append({"ssid": ssid, "gateways": list(gateways)})
        if not networks:
            print("No trusted gateways configured.")
        return {"ok": True, "networks": networks}

    @json_flag
    def blocked_gateways_mode(self, ssid_filter: str = "") -> dict:
        """List blocked gateways (notifications suppressed)."""
        networks: list[dict] = []
        for ssid, data in self.data_manager.usage_data.items():
            if ssid_filter and ssid != ssid_filter:
                continue
            gateways = data.get("blocked_gateways", [])
            if gateways:
                print(f"\n{ssid}:")
                for gw in gateways:
                    vendor = gw.get("vendor") or ""
                    mac = gw.get("mac") or ""
                    ip = gw.get("ip", "")
                    if vendor:
                        print(f"  {ip} ({mac}) [{vendor}]" if mac else f"  {ip} [{vendor}]")
                    else:
                        print(f"  {ip} ({mac})" if mac else f"  {ip}")
                networks.append({"ssid": ssid, "gateways": list(gateways)})
        if not networks:
            print("No blocked gateways configured.")
        return {"ok": True, "networks": networks}

    @json_flag
    def trust_gateway(self, ssid: str, gateway_ip: str, mac: str = "") -> dict:
        """Trust a gateway (MITM protection)."""
        self.data_manager.add_known_gateway(ssid, gateway_ip, mac or "")
        print(f"✓ Trusted gateway {gateway_ip} on {ssid}")
        return {"ok": True, "ssid": ssid, "gateway_ip": gateway_ip, "mac": mac}

    @json_flag
    def block_gateway(self, ssid: str, gateway_ip: str, mac: str = "") -> dict:
        """Block a gateway (suppress notifications)."""
        self.data_manager.add_blocked_gateway(ssid, gateway_ip, mac or "")
        print(f"✓ Blocked gateway {gateway_ip} on {ssid}")
        return {"ok": True, "ssid": ssid, "gateway_ip": gateway_ip, "mac": mac}

    @json_flag
    def unblock_gateway(self, ssid: str, gateway_ip: str) -> dict:
        """Unblock a gateway."""
        removed = self.data_manager.remove_blocked_gateway(ssid, gateway_ip)
        if removed:
            print(f"✓ Unblocked gateway {gateway_ip} on {ssid}")
            return {"ok": True, "ssid": ssid, "gateway_ip": gateway_ip}
        print(f"Gateway {gateway_ip} not found in blocked list for {ssid}")
        return {"ok": False, "ssid": ssid, "gateway_ip": gateway_ip}

    @json_flag
    def untrust_gateway(self, ssid: str, gateway_ip: str) -> dict:
        """Remove a trusted gateway."""
        removed = self.data_manager.remove_known_gateway(ssid, gateway_ip)
        if removed:
            print(f"✓ Removed trusted gateway {gateway_ip} on {ssid}")
            return {"ok": True, "ssid": ssid, "gateway_ip": gateway_ip}
        print(f"Gateway {gateway_ip} not found in trusted list for {ssid}")
        return {"ok": False, "ssid": ssid, "gateway_ip": gateway_ip}

    def _request_shutdown(self):
        """Called from signal handler — MUST be safe (no I/O, no blocking)."""
        self.running = False

    def _interruptible_sleep(self, duration: float) -> None:
        """Sleep in short increments so we notice self.running going False."""
        end = time.monotonic() + duration
        while self.running:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.1, remaining))

    def _cleanup(self):
        """Cleanup resources.

        Called on every shutdown path (daemon loop exit, watch Ctrl+C, main's
        KeyboardInterrupt handler). Always persists pending data and removes the
        PID file — previously the guard here skipped both once ``running`` was
        already False, so a normal shutdown dropped the final save and left a
        stale PID file behind.
        """
        self.running = False
        with contextlib.suppress(Exception):
            self.data_manager.save_data()
        with contextlib.suppress(Exception):
            self.process_manager.remove_pid_file()

    def _log_info(self, message: str) -> None:
        """Log info message to log file."""
        self.process_manager._log_info(message)


def _range_type(value: str) -> str:
    """Validate a --range value: Nm minutes, Nh hours, Nd days, Nw weeks, NM months."""
    parsed = parse_range(value)
    if parsed is None:
        if value not in ("", "today"):
            raise argparse.ArgumentTypeError(
                f"invalid range: '{value}' (use N m/h/d/w/M, e.g. 45m, 14h, 7d, 2w, 3M)"
            )
    elif parsed[1] < 1:
        raise argparse.ArgumentTypeError(f"invalid range: '{value}' (count must be >= 1)")
    return value


def main():
    """Main entry point"""
    # Check for --complete early (before any parsing)
    if "--complete" in sys.argv:
        idx = sys.argv.index("--complete")
        if idx + 2 < len(sys.argv):
            _handle_completion(sys.argv[idx + 1], sys.argv[idx + 2])
        sys.exit(0)

    parser = argparse.ArgumentParser(
        prog="wifi-tracker",
        description="WiFi Usage Tracker — monitor, limit, and secure your network.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
  MONITORING
    daemon, d           Start background monitoring
    watch, w            Live interactive dashboard
    status, s           Show usage statistics
    today, t            Quick one-line status
    graph, g            ASCII usage graph (24h)
    top-apps            Show apps using the network
    networks            Show saved networks

  LIMITS & ALERTS
    limit               Set data limit (daily/weekly/monthly)
    remove-limit        Remove a data limit
    usage-from          Set custom usage start date
    alert               Configure high-usage alerts

  SECURITY
    trust-gateway       Trust a gateway (MITM protection)
    trusted-gateways    List trusted gateways
    block-gateway       Block a gateway (suppress notifications)
    blocked-gateways    List blocked gateways
    unblock-gateway     Unblock a gateway
    untrust-gateway     Remove a trusted gateway
    mark-safe           Mark app as safe (won't alert/kill)
    safe-apps           List trusted apps
    kill-app            Kill app or auto-kill on limit
    kill-list           List auto-kill apps

  MANAGEMENT
    stop                Stop the daemon
    cleanup             Clean old data
    backup              Backup database to a timestamped .bak file
    install-service     Install systemd service
    remove-service      Remove systemd service

  RANGE (for graph, status, today)
    --range Nm          Last N minutes (e.g. 45m)
    --range Nh          Last N hours (e.g. 1h, 14h, 24h)
    --range Nd          Last N days (e.g. 7d, 14d, 30d)
    --range Nw          Last N weeks (e.g. 2w)
    --range NM          Last N months (e.g. 3M, 12M)

  EXAMPLES
    wifi-tracker daemon                         Start monitoring
    wifi-tracker limit HomeWiFi 5GB monthly     Set 5GB monthly cap
    wifi-tracker alert 2GB 1h                   Alert on 2GB/hour
    wifi-tracker graph --range 1h               Last hour per minute
    wifi-tracker graph --range 14d              Last 14 days
    wifi-tracker status --range 2w              Last 2 weeks stats
    wifi-tracker today --range 30m           Last 30 minutes
    wifi-tracker trust-gateway HomeWiFi 10.0.0.1 Trust your router
    wifi-tracker mark-safe HomeWiFi firefox --always  Always allow firefox
    wifi-tracker top-apps uv                    Show uv's command usage (uv add, uv sync…)
    wifi-tracker top-apps --days 7             Top apps over the last 7 days
    wifi-tracker today                          Quick status check
""",
    )

    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress desktop notifications")
    parser.add_argument(
        "--json", "-j", action="store_true", help="Output in JSON format (for status/today)"
    )

    # Global options
    parser.add_argument("--interface", "-i", help="Network interface to monitor")
    parser.add_argument("--interval", type=float, default=0.5, help="Update interval in seconds")

    subparsers = parser.add_subparsers(dest="command", help="See categories below")

    # ── Monitoring ──────────────────────────────────────────────
    subparsers.add_parser("daemon", aliases=["d"], help="Start background monitoring")
    subparsers.add_parser("watch", aliases=["w"], help="Live interactive dashboard")

    status_p = subparsers.add_parser("status", aliases=["s"], help="Show usage statistics")
    status_p.add_argument("--all", action="store_true", help="Show all networks")
    status_p.add_argument("--from-date", help="Start date (YYYY-MM-DD)")
    status_p.add_argument("--to-date", help="End date (YYYY-MM-DD)")
    status_p.add_argument(
        "--range",
        dest="range_str",
        default="24h",
        type=_range_type,
        help="Time range (default: 24h), e.g. 45m, 1h, 14h, 7d, 2w, 3M",
    )

    today_p = subparsers.add_parser("today", aliases=["t"], help="Quick one-line status")
    today_p.add_argument(
        "--range",
        dest="range_str",
        default="24h",
        type=_range_type,
        help="Time range (default: 24h), e.g. 45m, 1h, 14h, 7d, 2w, 3M",
    )

    graph_p = subparsers.add_parser("graph", aliases=["g"], help="ASCII usage graph")
    graph_p.add_argument("ssid", nargs="?", help="Network SSID (omit for current)")
    graph_p.add_argument(
        "--range",
        dest="range_str",
        default="24h",
        type=_range_type,
        help="Time range (default: 24h), e.g. 45m, 1h, 14h, 7d, 2w, 3M",
    )

    top_apps_p = subparsers.add_parser("top-apps", help="Show apps using the network")
    top_apps_p.add_argument(
        "app",
        nargs="?",
        help="App name to show its command breakdown (requires root collector)",
    )
    top_apps_p.add_argument(
        "--days",
        type=int,
        default=0,
        help="Aggregate the last N days of persisted history (e.g. 7) instead of the live snapshot",
    )
    subparsers.add_parser("networks", help="Show saved networks")

    # ── Limits & Alerts ─────────────────────────────────────────
    limit_p = subparsers.add_parser("limit", help="Set data limit")
    limit_p.add_argument("ssid", help="Network SSID")
    limit_p.add_argument("size", help="Limit size (e.g. 1GB, 500MB)")
    limit_p.add_argument("interval", choices=["daily", "weekly", "monthly"], help="Limit interval")

    rm_limit_p = subparsers.add_parser("remove-limit", help="Remove a data limit")
    rm_limit_p.add_argument("ssid", help="Network SSID")

    usage_p = subparsers.add_parser("usage-from", help="Set custom usage start date")
    usage_p.add_argument("ssid", help="Network SSID")
    usage_p.add_argument("date", help="Start date (YYYY-MM-DD or relative like 2weeks)")

    alert_p = subparsers.add_parser("alert", help="Configure high-usage alerts")
    alert_p.add_argument("args", nargs="*", help="show | <threshold> <window> (e.g. 2GB 1h)")

    # ── Security ────────────────────────────────────────────────
    trust_gw_p = subparsers.add_parser("trust-gateway", help="Trust a gateway (MITM protection)")
    trust_gw_p.add_argument("ssid", help="Network SSID")
    trust_gw_p.add_argument("gateway_ip", help="Gateway IP address")
    trust_gw_p.add_argument("--mac", help="Gateway MAC address (optional)")

    trusted_gw_p = subparsers.add_parser("trusted-gateways", help="List trusted gateways")
    trusted_gw_p.add_argument("ssid", nargs="?", help="Network SSID (omit for all)")

    block_gw_p = subparsers.add_parser(
        "block-gateway", help="Block a gateway (suppress notifications)"
    )
    block_gw_p.add_argument("ssid", help="Network SSID")
    block_gw_p.add_argument("gateway_ip", help="Gateway IP address")
    block_gw_p.add_argument("--mac", help="Gateway MAC address (optional)")

    unblock_gw_p = subparsers.add_parser("unblock-gateway", help="Unblock a gateway")
    unblock_gw_p.add_argument("ssid", help="Network SSID")
    unblock_gw_p.add_argument("gateway_ip", help="Gateway IP address")

    untrust_gw_p = subparsers.add_parser("untrust-gateway", help="Remove a trusted gateway")
    untrust_gw_p.add_argument("ssid", help="Network SSID")
    untrust_gw_p.add_argument("gateway_ip", help="Gateway IP address")

    blocked_gw_p = subparsers.add_parser("blocked-gateways", help="List blocked gateways")
    blocked_gw_p.add_argument("ssid", nargs="?", help="Network SSID (omit for all)")

    mark_safe_p = subparsers.add_parser("mark-safe", help="Mark app as safe (won't alert/kill)")
    mark_safe_p.add_argument("ssid", help="Network SSID")
    mark_safe_p.add_argument("app_name", help="Process/command name")
    mark_safe_p.add_argument("--always", action="store_true", help="Always safe (not just once)")

    safe_apps_p = subparsers.add_parser("safe-apps", help="List trusted apps")
    safe_apps_p.add_argument("ssid", nargs="?", help="Network SSID (omit for all)")

    kill_app_p = subparsers.add_parser("kill-app", help="Kill app or auto-kill on limit")
    kill_app_p.add_argument("ssid", help="Network SSID")
    kill_app_p.add_argument("app_name", help="Process/command name")
    kill_app_p.add_argument(
        "--always", action="store_true", help="Always kill when exceeding limit"
    )

    kill_list_p = subparsers.add_parser("kill-list", help="List auto-kill apps")
    kill_list_p.add_argument("ssid", nargs="?", help="Network SSID (omit for all)")

    # ── Management ──────────────────────────────────────────────
    subparsers.add_parser("stop", help="Stop the daemon")

    cleanup_p = subparsers.add_parser("cleanup", help="Clean old data")
    cleanup_p.add_argument(
        "days", nargs="?", type=int, default=90, help="Days to keep (default: 90)"
    )

    subparsers.add_parser("backup", help="Backup database to a timestamped .bak file")

    subparsers.add_parser("install-service", help="Install systemd service")
    subparsers.add_parser("remove-service", help="Remove systemd service")

    perapp_p = subparsers.add_parser(
        "perapp",
        help="Accurate per-app collector (root conntrack service)",
    )
    perapp_sub = perapp_p.add_subparsers(dest="perapp_action")
    perapp_install_p = perapp_sub.add_parser("install", help="Install root collector service")
    perapp_install_p.add_argument(
        "--interface", default="", help="WiFi interface (default: auto-detected)"
    )
    perapp_sub.add_parser("remove", help="Remove root collector service")
    perapp_sub.add_parser("status", help="Show collector status")

    _inject_json_flag(parser)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    # Apply quiet flag to suppress notifications
    if args.quiet:
        notifier.quiet = True

    # Resolve aliases
    command = args.command
    if command in ("d",):
        command = "daemon"
    elif command in ("w",):
        command = "watch"
    elif command in ("s",):
        command = "status"
    elif command in ("t",):
        command = "today"
    elif command in ("g",):
        command = "graph"

    # Create tracker instance
    tracker = WiFiTracker(args.interface, args.interval)
    tracker._json_output = args.json

    try:
        if command == "daemon":
            tracker.daemon_mode()
        elif command == "watch":
            tracker.watch_mode()
        elif command == "status":
            custom_start_date = None
            custom_end_date = None
            if args.from_date:
                custom_start_date = datetime.strptime(args.from_date, "%Y-%m-%d")
            if args.to_date:
                custom_end_date = datetime.strptime(args.to_date, "%Y-%m-%d")
            if args.from_date and not args.to_date:
                custom_end_date = datetime.now()
            if not custom_start_date and not custom_end_date:
                range_str = getattr(args, "range_str", "24h")
                parsed = parse_range(range_str)
                if range_str == "1h" or (parsed and parsed == ("h", 1)):
                    custom_start_date = datetime.now() - timedelta(hours=1)
                    custom_end_date = datetime.now()
                elif parsed:
                    unit, count = parsed
                    if unit == "m":
                        days = count / 1440
                    elif unit == "h":
                        days = count / 24
                    elif unit == "w":
                        days = count * 7
                    elif unit == "M":
                        days = count * 30
                    else:
                        days = count
                    custom_start_date = datetime.now() - timedelta(days=days)
                    custom_end_date = datetime.now()
                else:
                    custom_start_date = datetime.now() - timedelta(days=1)
                    custom_end_date = datetime.now()
            if args.all:
                tracker.status_all_mode(custom_start_date, custom_end_date)
            else:
                tracker.status_mode(custom_start_date, custom_end_date)
        elif command == "top-apps":
            tracker.top_apps_mode(getattr(args, "app", "") or "", getattr(args, "days", 0))
        elif command == "stop":
            tracker.stop_daemon()
        elif command == "networks":
            tracker.networks_mode()
        elif command == "limit":
            tracker.set_limit(args.ssid, args.size, args.interval)
        elif command == "remove-limit":
            tracker.remove_limit(args.ssid)
        elif command == "usage-from":
            tracker.set_usage_from(args.ssid, args.date)
        elif command == "cleanup":
            tracker.cleanup_data(args.days)
        elif command == "backup":
            tracker.backup_mode()
        elif command == "alert":
            tracker.alert_mode(args.args)
        elif command == "install-service":
            tracker.install_service()
        elif command == "remove-service":
            tracker.remove_service()
        elif command == "perapp":
            tracker._perapp_interface = getattr(args, "interface", "")
            tracker.perapp_mode(getattr(args, "perapp_action", "status") or "status")
        elif command == "today":
            tracker.today_mode(getattr(args, "range_str", "24h"))
        elif command == "graph":
            tracker.graph_mode(getattr(args, "ssid", None), getattr(args, "range_str", "24h"))
        elif command == "mark-safe":
            tracker.mark_safe(args.ssid, args.app_name, args.always)
        elif command == "kill-app":
            tracker.kill_app(args.ssid, args.app_name, args.always)
        elif command == "trust-gateway":
            tracker.trust_gateway(args.ssid, args.gateway_ip, args.mac or "")
        elif command == "block-gateway":
            tracker.block_gateway(args.ssid, args.gateway_ip, args.mac or "")
        elif command == "unblock-gateway":
            tracker.unblock_gateway(args.ssid, args.gateway_ip)
        elif command == "untrust-gateway":
            tracker.untrust_gateway(args.ssid, args.gateway_ip)
        elif command == "safe-apps":
            tracker.safe_apps_mode(args.ssid)
        elif command == "kill-list":
            tracker.kill_list_mode(args.ssid)
        elif command == "trusted-gateways":
            tracker.trusted_gateways_mode(args.ssid)
        elif command == "blocked-gateways":
            tracker.blocked_gateways_mode(args.ssid)

    except KeyboardInterrupt:
        print("\nInterrupted by user")
        tracker._cleanup()
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


_ALL_COMMANDS = [
    "daemon",
    "watch",
    "status",
    "today",
    "graph",
    "top-apps",
    "networks",
    "limit",
    "remove-limit",
    "usage-from",
    "alert",
    "trust-gateway",
    "trusted-gateways",
    "mark-safe",
    "safe-apps",
    "kill-app",
    "kill-list",
    "stop",
    "cleanup",
    "backup",
    "install-service",
    "remove-service",
    "perapp",
    "block-gateway",
    "blocked-gateways",
    "unblock-gateway",
    "untrust-gateway",
]

_COMMAND_FLAGS = {
    "status": ["--all", "--from-date", "--to-date", "--range"],
    "graph": ["--range"],
    "today": ["--range"],
    "top-apps": ["--days"],
    "daemon": ["--interface", "--interval"],
    "watch": ["--interface", "--interval"],
    "perapp": ["--interface"],
}

_GLOBAL_FLAGS = ["--interface", "-i", "--interval", "--quiet", "-q", "--json", "-j", "--version"]


class _CompletionContext:
    """State passed to each completion handler."""

    __slots__ = ("cur", "words", "prev", "cmd", "argc", "networks", "suggestions")

    def __init__(
        self,
        cur: str,
        words: list[str],
        prev: str,
        cmd: str,
        argc: int,
        networks: list[str],
    ) -> None:
        self.cur = cur
        self.words = words
        self.prev = prev
        self.cmd = cmd
        self.argc = argc
        self.networks = networks
        self.suggestions: list[str] = []


_COMPLETERS: list[tuple[Callable[[_CompletionContext], bool], tuple[str, ...]]] = []


def _completer(
    *commands: str,
) -> Callable[[Callable[[_CompletionContext], bool]], Callable[[_CompletionContext], bool]]:
    """
    Decorator registering a shell completion handler.

    Each handler receives a ``_CompletionContext`` and returns True when it
    handled the completion (stopping further handlers). Multiple commands can
    share one handler by passing them as arguments. Handlers are tried in
    registration order, so decorate most-specific cases first.
    """

    def decorator(fn: Callable[[_CompletionContext], bool]) -> Callable[[_CompletionContext], bool]:
        _COMPLETERS.append((fn, commands))
        return fn

    return decorator


@_completer("status")
def _complete_status_flags(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for hint in ["--all", "--from-date", "--to-date", "--range"]:
        if hint.startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("graph")
def _complete_graph_flags(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for hint in ["--range"]:
        if hint.startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("today")
def _complete_today_flags(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for hint in ["--range"]:
        if hint.startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("limit", "remove-limit", "usage-from", "mark-safe", "kill-app", "trust-gateway")
def _complete_ssid_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for net in ctx.networks:
        if net.lower().startswith(ctx.cur):
            ctx.suggestions.append(net)
    return True


@_completer("safe-apps", "kill-list", "trusted-gateways")
def _complete_optional_ssid_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for net in ctx.networks:
        if net.lower().startswith(ctx.cur):
            ctx.suggestions.append(net)
    return True


@_completer("mark-safe", "kill-app")
def _complete_app_name_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 2:
        return False
    try:
        from .process_manager import ProcessManager

        pm = ProcessManager("wifi-tracker")
        apps = pm.get_top_network_apps(limit=30)
        for app in apps:
            name = app.get("name", "")
            if name.startswith(ctx.cur):
                ctx.suggestions.append(name)
    except Exception:
        pass
    return True


@_completer("limit")
def _complete_limit_size_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 2:
        return False
    for hint in ["1GB", "2GB", "5GB", "10GB", "500MB"]:
        if hint.lower().startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("limit")
def _complete_limit_interval_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 3:
        return False
    for interval in ["daily", "weekly", "monthly"]:
        if interval.startswith(ctx.cur):
            ctx.suggestions.append(interval)
    return True


@_completer("alert")
def _complete_alert_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for hint in ["show", "1GB", "2GB", "5GB"]:
        if hint.lower().startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("perapp")
def _complete_perapp_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for sub in ["install", "remove", "status"]:
        if sub.startswith(ctx.cur):
            ctx.suggestions.append(sub)
    return True


@_completer("cleanup")
def _complete_cleanup_arg(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    for hint in ["30", "60", "90", "365"]:
        if hint.startswith(ctx.cur):
            ctx.suggestions.append(hint)
    return True


@_completer("top-apps")
def _complete_perapp_app_name(ctx: _CompletionContext) -> bool:
    if ctx.argc != 1:
        return False
    try:
        from . import perapp

        snapshot = perapp.read_snapshot(max_age=3600)
        for name in snapshot.get("apps") or {}:
            if name.startswith(ctx.cur):
                ctx.suggestions.append(name)
    except Exception:
        pass
    return True


@_completer("stop", "install-service", "remove-service", "networks", "backup")
def _complete_no_arg(ctx: _CompletionContext) -> bool:
    return ctx.argc == 1


def _complete_flag_values(ctx: _CompletionContext) -> bool:
    if ctx.prev == "--range":
        for hint in ["30m", "1h", "14h", "24h", "7d", "14d", "2w", "3M", "12M"]:
            if hint.startswith(ctx.cur):
                ctx.suggestions.append(hint)
        return True
    if ctx.prev in ("--from-date", "--to-date"):
        for hint in ["today", "yesterday"]:
            if hint.startswith(ctx.cur):
                ctx.suggestions.append(hint)
        return True
    if ctx.prev in ("--interface", "-i"):
        import glob

        for iface in glob.glob("/sys/class/net/*"):
            name = iface.split("/")[-1]
            if name.startswith(ctx.cur):
                ctx.suggestions.append(name)
        return True
    return False


def _handle_completion(shell: str, comp_word: str) -> None:
    """Output shell completion suggestions based on context."""
    all_words = os.environ.get("COMP_WORDS", comp_word).split()
    # Filter out everything except the actual command words
    words = []
    skip_next = False
    for w in all_words:
        if skip_next:
            skip_next = False
            continue
        if w == "--complete":
            skip_next = True
            continue
        if w in ("wifi-tracker", shell):
            continue
        if w:  # skip empty strings from trailing spaces
            words.append(w)

    cur = comp_word.lower()

    # Load saved networks
    networks = []
    try:
        from .data_manager import DataManager

        dm = DataManager()
        networks = [ssid for ssid in dm.usage_data if not ssid.startswith("_")]
    except Exception:
        pass

    # If cur is in words, it's being completed (not a new word)
    if words and words[-1].lower() == cur:
        words = words[:-1]

    prev = words[-1].lower() if words else ""
    cmd = words[0].lower() if words else ""
    argc = len(words)  # number of complete args (excluding current word)

    ctx = _CompletionContext(cur, words, prev, cmd, argc, networks)

    suggestions = []

    # If cur starts with --, suggest flags for the current command
    if cur.startswith("--") or cur.startswith("-"):
        flags = _GLOBAL_FLAGS + _COMMAND_FLAGS.get(cmd, [])
        for f in flags:
            if f.startswith(cur):
                suggestions.append(f)
    elif argc == 0:
        # No subcommand: show commands only
        for c in _ALL_COMMANDS:
            if c.startswith(cur):
                suggestions.append(c)
    else:
        # Try registered per-command handlers in order
        handled = False
        for handler, commands in _COMPLETERS:
            if cmd not in commands:
                continue
            if handler(ctx):
                suggestions = ctx.suggestions
                handled = True
                break
        if not handled:
            # Fall through to flag values, then to the command list
            if _complete_flag_values(ctx):
                suggestions = ctx.suggestions
            else:
                for c in _ALL_COMMANDS:
                    if c.startswith(cur):
                        suggestions.append(c)

    # Output suggestions
    result = sorted(set(suggestions))
    if not result:
        return

    if shell in ("fish", "zsh"):
        # Fish and zsh need one suggestion per line
        print("\n".join(result))
    else:
        # Columnar output for bash/zsh
        try:
            import shutil

            term_width = shutil.get_terminal_size().columns
        except Exception:
            term_width = 80

        max_len = max(len(s) for s in result)
        col_width = max_len + 2
        cols = max(1, term_width // col_width)

        lines = []
        for i in range(0, len(result), cols):
            row = result[i : i + cols]
            lines.append("".join(s.ljust(col_width) for s in row))

        print("\n".join(lines))


if __name__ == "__main__":
    main()
