"""Regression tests for the v0.2.1 accuracy fixes."""

import threading
from datetime import datetime, timedelta
from unittest import mock

import pytest

from wifi_tracker_modules import perapp_collector as pc
from wifi_tracker_modules.alert_manager import AlertManager
from wifi_tracker_modules.app_manager import AppManager
from wifi_tracker_modules.cli import WiFiTracker
from wifi_tracker_modules.data_manager import DataManager
from wifi_tracker_modules.display_manager import DisplayManager

NET = "TestNet"
SEND = "wifi_tracker_modules.app_manager.notifier.send_notification"


@pytest.fixture
def open_dm(data_files):
    """Open another DataManager on the same database, like a second process."""
    return lambda: DataManager(str(data_files[0]), str(data_files[1]))


@pytest.fixture
def tracker(temp_dir, monkeypatch):
    for var in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"):
        path = temp_dir / var
        path.mkdir()
        monkeypatch.setenv(var, str(path))
    return WiFiTracker(interface="wlan0", interval=0.1)


def set_today_usage(dm, amount):
    now = datetime.now()
    dm.update_usage(NET, 0, 0, now)
    day = dm.usage_data[NET]["daily"][now.strftime("%Y-%m-%d")]
    day.update(rx=amount, minutely={"00:00": amount})


# --- Limits shared between the CLI and the daemon ---


def test_refresh_limits_sees_set_change_and_remove(open_dm):
    cli = open_dm()
    cli.set_limit(NET, 1000)
    daemon = open_dm()
    cli.set_limit(NET, 5000)
    cli.set_limit("Other", 7)
    daemon.refresh_limits()
    assert daemon.limits_data[NET]["limit"] == 5000
    assert "Other" in daemon.limits_data
    cli.remove_limit(NET)
    daemon.refresh_limits()
    assert NET not in daemon.limits_data


def test_stale_daemon_flag_does_not_overwrite_new_limit(open_dm):
    cli = open_dm()
    cli.set_limit(NET, 1000)
    daemon = open_dm()
    cli.set_limit(NET, 5000)
    cli.set_limit("Other", 7)
    daemon.update_limit_status(NET, "notified_100", True)
    disk = open_dm().limits_data
    assert disk[NET]["limit"] == 5000
    assert disk[NET]["notified_100"] is False
    assert "Other" in disk


def test_stale_daemon_flag_does_not_resurrect_removed_limit(open_dm):
    cli = open_dm()
    cli.set_limit(NET, 1000)
    daemon = open_dm()
    cli.remove_limit(NET)
    daemon.update_limit_status(NET, "notified_80", True)
    assert NET not in open_dm().limits_data


def test_flag_is_stored_when_limit_is_current(open_dm):
    dm = open_dm()
    dm.set_limit(NET, 1000)
    dm.update_limit_status(NET, "notified_80", True)
    assert dm.limits_data[NET]["notified_80"] is True
    assert open_dm().limits_data[NET]["notified_80"] is True


def test_refresh_limits_keeps_copy_when_read_fails(open_dm):
    dm = open_dm()
    dm.set_limit(NET, 1000)
    dm._conn.close()
    dm.refresh_limits()
    assert dm.limits_data[NET]["limit"] == 1000


@pytest.mark.parametrize("malformed", [False, True])
def test_alert_usage_respects_usage_from(open_dm, malformed):
    dm = open_dm()
    now = datetime.now()
    set_today_usage(dm, 100)
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    dm.usage_data[NET]["daily"][yesterday] = {"rx": 900, "tx": 0}
    start = "not-a-date" if malformed else now.strftime("%Y-%m-%d")
    dm.set_limit(NET, 1000, "daily" if malformed else "monthly", usage_from=start)
    assert AlertManager(dm, None).get_current_period_usage(NET, DisplayManager()) == 100


# --- Gateway prompt ---

MEASUREMENT = {"gateway_ip": "10.0.0.1", "gateway_mac": "AA", "vendor": "V"}
ASK = "wifi_tracker_modules.cli.notifier.ask_gateway_trust"


def test_gateway_prompt_does_not_block_and_answer_is_applied(tracker):
    release = threading.Event()

    def slow_answer(*_args):
        release.wait(5)
        return "trust"

    with mock.patch(ASK, side_effect=slow_answer):
        tracker._check_gateway(NET, MEASUREMENT)
        tracker._apply_gateway_answers()
        assert not tracker.data_manager.is_known_gateway(NET, "10.0.0.1")
        release.set()
        tracker._gateway_threads[-1].join(5)
    tracker._apply_gateway_answers()
    assert tracker.data_manager.is_known_gateway(NET, "10.0.0.1")


def test_gateway_prompt_failure_is_ignored(tracker):
    with mock.patch(ASK, side_effect=RuntimeError("boom")):
        tracker._check_gateway(NET, MEASUREMENT)
        tracker._gateway_threads[-1].join(5)
    tracker._apply_gateway_answers()
    assert not tracker.data_manager.is_known_gateway(NET, "10.0.0.1")
    assert not tracker.data_manager.is_blocked_gateway(NET, "10.0.0.1")


# --- Collector ---


def flow(sent, recv, sport="1000"):
    out = {"src": "10.0.0.2", "sport": sport, "dst": "1.1.1.1", "dport": "443", "bytes": str(sent)}
    back = {"src": "1.1.1.1", "sport": "443", "dst": "10.0.0.2", "dport": sport, "bytes": str(recv)}
    return ("tcp", out, back)


@pytest.fixture
def run_samples(monkeypatch, temp_dir):
    monkeypatch.setattr(pc, "HISTORY_PATH", str(temp_dir / "history.json"))
    sockets = {"6": {i: ("10.0.0.2", 999 + i, "1.1.1.1", 443) for i in (1, 2)}, "17": {}}
    monkeypatch.setattr(pc, "read_sockets", lambda: sockets)
    monkeypatch.setattr(pc, "build_pid_map", lambda: {1: 11, 2: 22})
    monkeypatch.setattr(pc, "process_name", lambda pid: "app")
    monkeypatch.setattr(pc, "process_command", lambda pid: "app")

    def run(*samples):
        collector = pc.Collector("wlan0")
        for sample in samples:
            monkeypatch.setattr(pc, "read_flows", lambda s=sample: s)
            collector.sample()
        entry = collector.app_cum.get("app", {"sent": 0, "recv": 0})
        return entry["sent"], entry["recv"]

    return run


def test_new_connection_counts_in_full(run_samples):
    assert run_samples([flow(5, 5)], [flow(5, 5), flow(10, 800, "1001")]) == (10, 800)


def test_first_sample_is_only_a_baseline(run_samples):
    assert run_samples([flow(10, 800)]) == (0, 0)


def test_unreadable_table_does_not_recount_old_traffic(run_samples):
    assert run_samples([flow(10, 800)], None, [flow(11, 805)]) == (1, 5)


def test_unreadable_first_sample_is_not_a_baseline(run_samples):
    assert run_samples(None, [flow(10, 800)]) == (0, 0)


def test_reused_connection_counts_from_zero(run_samples):
    assert run_samples([flow(100, 900)], [flow(3, 40)]) == (3, 40)


def test_read_flows_reports_unreadable_table(monkeypatch, temp_dir):
    monkeypatch.setattr(pc, "CONNTRACK_FILE", str(temp_dir / "missing"))
    assert pc.read_flows() is None


# --- App alerts and auto-kill ---


@pytest.fixture
def apps(open_dm):
    dm = open_dm()
    set_today_usage(dm, 0)
    return AppManager(dm, mock.MagicMock(), DisplayManager())


def test_app_first_seen_after_baseline_is_recorded_in_full(apps):
    snaps = [
        {"apps": {"old": {"sent": 1, "recv": 1}}},
        {"apps": {"old": {"sent": 1, "recv": 1}, "new": {"sent": 2, "recv": 70}}},
    ]
    with mock.patch("wifi_tracker_modules.app_manager.perapp.read_snapshot", side_effect=snaps):
        apps._record_from_collector(NET, datetime.now())
        apps._record_from_collector(NET, datetime.now())
    usage = apps.data_manager.usage_data[NET]["app_usage"]
    assert "old" not in usage
    assert usage["new"]["entries"][0]["recv"] == 70


def check_alerts(apps, high, notified, ssid=NET):
    """Run one alert check with the given high-usage apps; return alerts sent."""
    found = [{"name": n, "total_bytes": 10} for n in high]
    with (
        mock.patch.object(apps, "_record_from_collector", return_value=True),
        mock.patch.object(apps.data_manager, "get_high_usage_apps", return_value=found),
        mock.patch(SEND) as send,
    ):
        apps.check_high_usage_apps(ssid, notified)
    return send.call_count


def test_alert_rearms_after_dropping_below_threshold(apps):
    notified = set()
    assert [check_alerts(apps, h, notified) for h in (["a"], ["a"], [], ["a"])] == [1, 0, 0, 1]


def test_alert_state_is_separate_per_network(apps):
    notified = set()
    assert check_alerts(apps, ["a"], notified) == 1
    assert check_alerts(apps, [], notified, "Other") == 0
    assert check_alerts(apps, ["a"], notified) == 0


def test_one_time_safe_suppresses_one_alert(apps):
    apps.data_manager.mark_app_safe(NET, "a")
    notified = set()
    assert [check_alerts(apps, h, notified) for h in (["a"], ["a"], [], ["a"])] == [0, 0, 0, 1]
    assert not apps.data_manager.is_safe_app(NET, "a")


def enforce(apps):
    with mock.patch.object(apps.data_manager, "kill_app", return_value=1) as kill, mock.patch(SEND):
        killed = apps.enforce_kill_list(NET)
    assert [c.args[0] for c in kill.call_args_list] == killed
    return killed


def test_kill_list_enforced_at_cap(apps):
    dm = apps.data_manager
    dm.mark_app_kill(NET, "bad", always=True)
    dm.mark_app_kill(NET, "once", always=False)
    dm.mark_app_kill(NET, "safe", always=True)
    dm.mark_app_safe(NET, "safe", always=True)
    set_today_usage(dm, 1000)
    assert enforce(apps) == []  # no cap set
    dm.set_limit(NET, 1001, "daily")
    assert enforce(apps) == []  # below the cap
    dm.set_limit(NET, 1000, "daily")
    assert enforce(apps) == ["bad"]


def test_kill_list_uses_a_cap_raised_by_the_cli(apps, open_dm):
    dm = apps.data_manager
    dm.mark_app_kill(NET, "bad", always=True)
    set_today_usage(dm, 1000)
    dm.set_limit(NET, 1000, "daily")
    open_dm().set_limit(NET, 9000, "daily")
    assert enforce(apps) == []


def test_kill_notifies_once_until_back_under_cap(apps):
    dm = apps.data_manager
    dm.mark_app_kill(NET, "bad", always=True)
    dm.set_limit(NET, 1000, "daily")
    counts = []
    with mock.patch.object(dm, "kill_app", return_value=1), mock.patch(SEND) as send:
        for usage in (1000, 1000, 0, 1000):
            set_today_usage(dm, usage)
            apps.enforce_kill_list(NET)
            counts.append(send.call_count)
    assert counts == [1, 1, 1, 2]


def test_kill_app_skips_own_process(apps):
    import os

    own, other = mock.MagicMock(), mock.MagicMock()
    own.info = {"pid": os.getpid(), "name": "python"}
    other.info = {"pid": -1, "name": "python"}
    with mock.patch("psutil.process_iter", return_value=[own, other]):
        assert apps.data_manager.kill_app("python") == 1
    own.kill.assert_not_called()


def test_kill_app_without_always_is_not_listed(tracker, capsys):
    with mock.patch.object(tracker.data_manager, "kill_app", return_value=1):
        tracker.kill_app(NET, "bad")
        assert "auto-kill" not in capsys.readouterr().out
        assert not tracker.data_manager.is_kill_app(NET, "bad")
        tracker.kill_app(NET, "bad", always=True)
    assert tracker.data_manager.is_kill_app(NET, "bad")


def test_daemon_loop_refreshes_limits_and_enforces(tracker):
    tracker.running = True
    measurement = {"ssid": NET, "rx_bytes": 1, "tx_bytes": 1}

    def stop(ssid):
        tracker.running = False
        return []

    with (
        mock.patch("wifi_tracker_modules.cli.Config.SAVE_INTERVAL", 0),
        mock.patch.object(tracker.monitor, "get_measurement", return_value=measurement),
        mock.patch.object(tracker, "_monitoring_tick"),
        mock.patch.object(tracker, "_check_high_usage_periodically", return_value=0.0),
        mock.patch.object(tracker.app_manager, "check_new_apps"),
        mock.patch.object(tracker.alert_manager, "send_daily_summary"),
        mock.patch.object(tracker.data_manager, "refresh_limits") as refresh,
        mock.patch.object(tracker.app_manager, "enforce_kill_list", side_effect=stop) as kill,
    ):
        tracker._daemon_monitoring_loop()
    refresh.assert_called()
    kill.assert_called_once_with(NET)
