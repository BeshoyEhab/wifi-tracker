"""Tests for renewal cycles, learning from readings, forecasts and export."""

import csv
import io
from datetime import date, datetime, timedelta
from unittest import mock

import pytest

from wifi_tracker_modules import forecast
from wifi_tracker_modules.app_manager import AppManager
from wifi_tracker_modules.cli import WiFiTracker
from wifi_tracker_modules.data_manager import DataManager
from wifi_tracker_modules.display_manager import DisplayManager
from wifi_tracker_modules.quota import QuotaManager

NET = "Home"
GB = 1024**3
SEND = "wifi_tracker_modules.quota.notifier.send_notification"


class Home:
    """A home with a movable clock and a laptop that uses data."""

    def __init__(self, dm):
        self.dm = dm
        self.now = datetime(2026, 12, 1, 12, 0)
        dm.usage_data[NET] = {"total_rx": 500 * GB, "total_tx": 0, "daily": {}}
        self.quota = QuotaManager(dm, clock=lambda: self.now)

    def history(self, days, amount=5 * GB):
        for i in range(1, days + 1):
            key = (self.now - timedelta(days=i)).strftime("%Y-%m-%d")
            self.dm.usage_data[NET]["daily"][key] = {"rx": int(amount), "tx": 0}

    def use(self, gb, days=0.0):
        self.now += timedelta(days=days)
        self.dm.usage_data[NET]["total_rx"] += int(gb * GB)


@pytest.fixture
def home(data_manager):
    return Home(data_manager)


# --- Forecast models ---


def series(n, fn):
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(n)]
    return days, [fn(d) for d in days]


def test_all_models_predict_a_constant():
    days, values = series(40, lambda d: 5.0)
    future = [days[-1] + timedelta(days=i) for i in range(1, 15)]
    for name in forecast.MODELS:
        assert forecast.predict(name, days, values, future) == pytest.approx([5.0] * 14)


def test_weekday_model_is_chosen_for_a_strong_weekly_pattern():
    days, values = series(120, lambda d: 20.0 if d.weekday() == 4 else 2.0)
    assert forecast.choose_model(days, values, forecast.DEFAULT_MODEL) == "weekday"


def test_model_is_kept_without_a_clear_winner_or_enough_data():
    days, values = series(120, lambda d: 5.0)
    assert forecast.choose_model(days, values, "average") == "average"
    days, values = series(20, lambda d: 20.0 if d.weekday() == 4 else 2.0)
    assert forecast.choose_model(days, values, "weighted") == "weighted"


# --- Cycles ---


def test_first_renew_needs_size_and_known_network(home):
    with pytest.raises(ValueError, match="size"):
        home.quota.renew(NET)
    with pytest.raises(ValueError, match="Unknown network"):
        home.quota.renew("Typo", 140 * GB)
    with pytest.raises(ValueError):
        home.quota.renew(NET, 0)


def test_cycle_counts_from_the_moment_of_renewal(home):
    home.quota.renew(NET, 140 * GB)
    home.use(10, days=2)
    status = home.quota.status(NET)
    assert status.left == 130 * GB
    assert status.others_rate is None
    assert status.plan_end == datetime(2026, 12, 31, 12, 0)


def test_renewing_closes_the_last_cycle_and_reuses_its_settings(home):
    home.quota.renew(NET, 140 * GB, plan_days=28)
    home.use(100, days=20)
    result = home.quota.renew(NET)
    assert (result.cycle.quota, result.cycle.plan_days) == (140 * GB, 28)
    assert result.previous.laptop_used == 100 * GB
    assert (result.previous.ended_at - result.previous.started_at).days == 20
    assert home.quota.status(NET).left == 140 * GB
    assert len(home.quota.cycles(NET)) == 2


def test_renewing_again_within_an_hour_corrects_the_cycle(home):
    home.quota.renew(NET, 100 * GB)
    home.use(50, days=10)
    home.quota.renew(NET, 150 * GB)
    home.use(1, days=0.01)
    home.quota.add_reading(NET, 139 * GB)
    result = home.quota.renew(NET, 140 * GB)
    assert result.corrected
    cycles = home.quota.cycles(NET)
    assert [c.quota for c in cycles] == [100 * GB, 140 * GB]
    assert home.quota.status(NET).left == 139 * GB  # the reading is kept


def test_correction_keeps_the_original_start(home):
    home.quota.renew(NET, 14 * GB)
    start = home.now
    home.use(1, days=0.01)
    assert home.quota.renew(NET, 140 * GB).cycle.started_at == start


def test_renewal_in_the_past_counts_usage_since_then(home):
    home.history(10)
    result = home.quota.renew(NET, 140 * GB, started_at=datetime(2026, 11, 28))
    assert result.cycle.started_at == datetime(2026, 11, 28)
    assert home.quota.status(NET).left == 125 * GB


def test_renewal_date_must_make_sense(home):
    with pytest.raises(ValueError, match="future"):
        home.quota.renew(NET, 140 * GB, started_at=home.now + timedelta(days=1))
    home.quota.renew(NET, 140 * GB)
    home.use(5, days=5)
    home.quota.add_reading(NET, 100 * GB)
    home.use(1, days=1)
    with pytest.raises(ValueError, match="after"):
        home.quota.renew(NET, started_at=home.now - timedelta(days=2))
    assert len(home.quota.cycles(NET)) == 1


def test_cycles_survive_reopening(home, data_files):
    home.quota.renew(NET, 140 * GB)
    other = DataManager(str(data_files[0]), str(data_files[1]))
    assert QuotaManager(other).current(NET).quota == 140 * GB


# --- Readings and other devices ---


def test_reading_needs_a_cycle_and_a_valid_amount(home):
    with pytest.raises(ValueError, match="renew"):
        home.quota.add_reading(NET, GB)
    home.quota.renew(NET, 140 * GB)
    with pytest.raises(ValueError):
        home.quota.add_reading(NET, 141 * GB)
    with pytest.raises(ValueError):
        home.quota.add_reading(NET, -1)


def test_other_devices_are_learned_from_a_reading(home):
    home.quota.renew(NET, 140 * GB)
    home.use(20, days=4)
    home.quota.add_reading(NET, 108 * GB)  # home used 32, laptop 20
    status = home.quota.status(NET)
    assert status.left == 108 * GB
    assert status.others_rate == pytest.approx(3 * GB)
    home.use(5, days=1)
    status = home.quota.status(NET)
    assert status.left == pytest.approx(100 * GB, rel=1e-6)
    assert status.measured_left == 103 * GB


def test_reading_right_after_renewal_is_a_starting_point(home):
    home.quota.renew(NET, 140 * GB)
    home.quota.add_reading(NET, 85 * GB)
    assert home.quota.status(NET).others_rate is None
    home.use(10, days=2)
    home.quota.add_reading(NET, 71 * GB)
    assert home.quota.status(NET).others_rate == pytest.approx(2 * GB)


def test_other_devices_never_go_negative(home):
    home.quota.renew(NET, 140 * GB)
    home.use(20, days=4)
    home.quota.add_reading(NET, 125 * GB)
    assert home.quota.status(NET).others_rate == 0


def test_increased_remaining_is_not_learned_as_usage(home):
    home.quota.renew(NET, 140 * GB)
    home.use(10, days=2)
    home.quota.add_reading(NET, 126 * GB)
    home.use(10, days=2)
    home.quota.add_reading(NET, 130 * GB)  # provider added a bonus
    status = home.quota.status(NET)
    assert status.left == 130 * GB
    assert status.others_rate == pytest.approx(2 * GB)


def test_learned_rate_carries_into_the_next_cycle(home):
    home.quota.renew(NET, 140 * GB)
    home.use(20, days=4)
    home.quota.add_reading(NET, 108 * GB)
    home.use(5, days=1)
    result = home.quota.renew(NET)
    assert result.previous.home_used == pytest.approx(40 * GB, rel=1e-6)
    assert home.quota.status(NET).others_rate == pytest.approx(3 * GB)


# --- Run-out forecast ---


def test_run_out_range_and_budget(home):
    home.history(60)
    home.quota.renew(NET, 100 * GB)
    status = home.quota.status(NET)
    assert status.laptop_rate == pytest.approx(5 * GB)
    assert status.run_out == home.now + timedelta(days=20)
    assert status.run_out_early < status.run_out < status.run_out_late
    assert status.daily_budget == pytest.approx(100 * GB / 30)


def test_no_history_gives_no_date(home):
    home.quota.renew(NET, 100 * GB)
    status = home.quota.status(NET)
    assert status.run_out is None
    assert status.laptop_rate == 0


def test_days_after_running_out_are_not_learned(home):
    home.history(40)
    home.quota.renew(NET, 50 * GB)
    home.use(50, days=1)
    home.quota.add_reading(NET, 0)
    for i in range(1, 11):
        key = (home.now + timedelta(days=i)).strftime("%Y-%m-%d")
        home.dm.usage_data[NET]["daily"][key] = {"rx": 0, "tx": 0}
    home.dm.usage_data[NET]["daily"]["2026-12-01"] = {"rx": 5 * GB, "tx": 0}
    home.dm.usage_data[NET]["daily"]["2026-12-02"] = {"rx": 5 * GB, "tx": 0}
    home.use(0, days=10)
    home.quota.renew(NET)
    assert home.quota.status(NET).laptop_rate == pytest.approx(5 * GB)


def test_after_plan_end(home):
    home.history(30)
    home.quota.renew(NET, 140 * GB, plan_days=10)
    home.use(1, days=11)
    status = home.quota.status(NET)
    assert status.plan_ended
    assert status.daily_budget is None


# --- Alerts and auto-kill ---


def alerts(home):
    with mock.patch(SEND) as send:
        home.quota.check_alerts(NET)
    return [call.args[0] for call in send.call_args_list]


def test_threshold_alerts_fire_once_per_cycle(home):
    home.quota.renew(NET, 100 * GB)
    assert alerts(home) == []
    home.use(85)
    assert alerts(home) == ["Quota Warning"]
    assert alerts(home) == []
    home.use(15)
    assert alerts(home) == ["Quota Used Up"]
    assert alerts(home) == []
    home.use(0, days=1)
    home.quota.renew(NET)
    home.use(85)
    assert alerts(home) == ["Quota Warning"]


def test_jumping_past_the_quota_sends_one_alert(home):
    home.quota.renew(NET, 100 * GB)
    home.use(120)
    assert alerts(home) == ["Quota Used Up"]


def test_alert_rearms_when_a_reading_corrects_the_estimate(home):
    home.quota.renew(NET, 100 * GB)
    home.use(85)
    assert alerts(home) == ["Quota Warning"]
    home.quota.add_reading(NET, 60 * GB)
    assert alerts(home) == []
    home.use(45)
    assert alerts(home) == ["Quota Warning"]


def test_early_warning_once(home):
    home.history(60)
    home.quota.renew(NET, 100 * GB)
    assert alerts(home) == []  # too soon to say
    home.use(5, days=1.5)
    assert alerts(home) == ["Quota May Run Out Early"]
    assert alerts(home) == []


def test_no_alerts_after_plan_end(home):
    home.quota.renew(NET, 100 * GB, plan_days=5)
    home.use(200, days=6)
    assert alerts(home) == []


def test_auto_kill_needs_measured_usage(home):
    home.dm.mark_app_kill(NET, "bad", always=True)
    home.quota.renew(NET, 140 * GB)
    home.use(20, days=4)
    home.quota.add_reading(NET, 60 * GB)  # others: 15 GB/day
    home.use(1, days=6)
    assert home.quota.status(NET).left == 0
    assert not home.quota.exhausted(NET)  # only an estimate
    home.quota.add_reading(NET, 0)
    assert home.quota.exhausted(NET)
    home.now += timedelta(days=30)
    assert not home.quota.exhausted(NET)  # plan ended; probably renewed


def test_kill_list_runs_when_quota_is_exhausted(home):
    home.dm.mark_app_kill(NET, "bad", always=True)
    home.quota = QuotaManager(home.dm)
    home.quota.renew(NET, 10 * GB)
    apps = AppManager(home.dm, mock.MagicMock(), DisplayManager())
    with (
        mock.patch.object(home.dm, "kill_app", return_value=1),
        mock.patch("wifi_tracker_modules.app_manager.notifier.send_notification"),
    ):
        assert apps.enforce_kill_list(NET) == []
        home.use(10)
        assert apps.enforce_kill_list(NET) == ["bad"]


# --- Retention ---


def test_cleanup_keeps_daily_totals(data_manager, data_files):
    old = datetime.now() - timedelta(days=200)
    data_manager.update_usage(NET, 0, 0, old)
    data_manager.update_usage(NET, 700, 0, old + timedelta(seconds=1))
    data_manager.save_data()
    key = old.strftime("%Y-%m-%d")
    data_manager.cleanup_old_data(90)
    data_manager.save_data()
    day = DataManager(str(data_files[0]), str(data_files[1])).usage_data[NET]["daily"][key]
    assert day["rx"] == 700
    assert not day["hourly"] and not day["minutely"]
    assert data_manager.cleanup_old_data(90) == 0
    assert data_manager.cleanup_old_data(90, include_daily=True) == 1
    data_manager.save_data()
    fresh = DataManager(str(data_files[0]), str(data_files[1]))
    assert key not in fresh.usage_data[NET]["daily"]


# --- Commands ---


@pytest.fixture
def tracker(temp_dir, monkeypatch):
    for var in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"):
        path = temp_dir / var
        path.mkdir()
        monkeypatch.setenv(var, str(path))
    t = WiFiTracker(interface="wlan0", interval=0.1)
    daily = {
        "2026-10-30": {"rx": 10, "tx": 1},
        "2026-10-31": {"rx": 20, "tx": 2},
        "2026-11-01": {"rx": 5, "tx": 0},
    }
    t.data_manager.usage_data[NET] = {"total_rx": 0, "total_tx": 0, "daily": daily}
    monkeypatch.setattr(t.monitor, "get_current_ssid", lambda: NET)
    return t


def test_renew_remaining_and_quota_commands(tracker, capsys):
    assert tracker.renew_quota(NET, "140GB")["ok"]
    out = capsys.readouterr().out
    assert "140" in out
    payload = tracker.quota_mode()
    assert payload["left_bytes"] == 140 * GB
    assert "only counts this laptop" in capsys.readouterr().out
    assert tracker.set_remaining(NET, "85GB")["ok"]
    assert tracker.quota_mode(NET)["left_bytes"] == 85 * GB
    assert len(tracker.quota_mode(NET, history=True)["cycles"]) == 1


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.renew_quota(NET, "banana"),
        lambda t: t.renew_quota(NET, "140GB", when="someday"),
        lambda t: t.renew_quota(NET, "140GB", days=0),
        lambda t: t.set_remaining(NET, "85GB"),
        lambda t: t.quota_mode(),
    ],
)
def test_bad_input_is_reported(tracker, call):
    payload = call(tracker)
    assert payload["ok"] is False and payload["error"]


def test_today_mentions_quota(tracker, capsys):
    tracker.renew_quota(NET, "140GB")
    with (
        mock.patch.object(tracker.monitor, "get_measurement", return_value={"ssid": NET}),
        mock.patch.object(tracker.process_manager, "get_top_network_apps", return_value=[]),
    ):
        tracker.today_mode()
    assert "140.0 GB left" in " ".join(capsys.readouterr().out.split())


def test_export_monthly_to_stdout(tracker, capsys):
    tracker.export_mode("monthly")
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert [(r["month"], r["total_bytes"]) for r in rows] == [("2026-10", "33"), ("2026-11", "5")]


def test_export_daily_and_cycles_to_file(tracker, temp_dir):
    target = temp_dir / "out.csv"
    assert tracker.export_mode("daily", NET, str(target))["count"] == 3
    assert len(target.read_text().splitlines()) == 4
    before = target.read_text()
    assert tracker.export_mode("monthly", NET, str(target))["ok"] is False
    assert target.read_text() == before  # never overwritten
    tracker.renew_quota(NET, "140GB")
    assert tracker.export_mode("cycles", NET, str(temp_dir / "c.csv"))["count"] == 1
