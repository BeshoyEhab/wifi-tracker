"""
Quota Module for WiFi Tracker
Tracks a shared internet quota from one renewal to the next: what is left, how
much other devices use, and when it will run out.
"""

import contextlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from . import forecast
from .display_manager import DisplayManager
from .notification_manager import Urgency, notifier

DEFAULT_PLAN_DAYS = 30
CORRECTION_WINDOW = timedelta(hours=1)
MIN_READING_GAP = 0.25  # days; closer readings are too noisy to learn from
MIN_LEARNED_DAYS = 0.5
READING_HALF_LIFE = 14.0  # days
HISTORY_DAYS = 180
MODEL_CHECK_DAYS = 7
MAX_FORECAST_DAYS = 400
MODEL_KEY = "quota_models"


@dataclass
class Cycle:
    """One plan period, from a renewal to the next."""

    id: int
    ssid: str
    started_at: datetime
    created_at: datetime
    quota: int
    plan_days: int
    start_total: int  # network's lifetime bytes on this laptop at the start
    ended_at: datetime | None
    laptop_used: int | None
    home_used: int | None
    alerts: set[str]

    @property
    def plan_end(self) -> datetime:
        return self.started_at + timedelta(days=self.plan_days)


@dataclass
class Anchor:
    """A moment at which the remaining quota was known."""

    at: datetime
    remaining: int
    total: int


@dataclass
class RenewResult:
    cycle: Cycle
    previous: Cycle | None
    corrected: bool


@dataclass
class QuotaStatus:
    cycle: Cycle
    left: int  # best estimate, including other devices
    measured_left: int  # upper bound: readings and this laptop only
    laptop_rate: float  # bytes per day
    others_rate: float | None  # bytes per day; None until learned
    last_reading: datetime | None
    model: str
    run_out: datetime | None
    run_out_early: datetime | None
    run_out_late: datetime | None
    plan_end: datetime
    plan_ended: bool
    daily_budget: float | None

    @property
    def used_percent(self) -> float:
        return 100 * (self.cycle.quota - self.left) / self.cycle.quota


class QuotaManager:
    """Stores renewal cycles and readings, and forecasts when the quota runs out."""

    _COLUMNS = (
        "id, ssid, started_at, created_at, quota, plan_days, start_total, "
        "ended_at, laptop_used, home_used, alerts"
    )

    def __init__(self, data_manager, clock: Callable[[], datetime] | None = None):
        self.data_manager = data_manager
        self._clock = clock or datetime.now
        self._display = DisplayManager()

    # --- Storage ---

    @property
    def _conn(self) -> sqlite3.Connection:
        return self.data_manager._conn

    @staticmethod
    def _cycle(row: tuple) -> Cycle:
        return Cycle(
            id=row[0],
            ssid=row[1],
            started_at=datetime.fromisoformat(row[2]),
            created_at=datetime.fromisoformat(row[3]),
            quota=row[4],
            plan_days=row[5],
            start_total=row[6],
            ended_at=datetime.fromisoformat(row[7]) if row[7] else None,
            laptop_used=row[8],
            home_used=row[9],
            alerts=set(filter(None, row[10].split(","))),
        )

    def cycles(self, ssid: str | None = None) -> list[Cycle]:
        """All cycles, oldest first."""
        rows = self._conn.execute(
            f"SELECT {self._COLUMNS} FROM quota_cycles "
            "WHERE ? IS NULL OR ssid = ? ORDER BY started_at, id",
            (ssid, ssid),
        )
        return [self._cycle(row) for row in rows]

    def current(self, ssid: str) -> Cycle | None:
        """The network's open cycle, if any."""
        row = self._conn.execute(
            f"SELECT {self._COLUMNS} FROM quota_cycles "
            "WHERE ssid = ? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
            (ssid,),
        ).fetchone()
        return self._cycle(row) if row else None

    def _anchors(self, cycle: Cycle) -> list[Anchor]:
        rows = self._conn.execute(
            "SELECT ts, remaining, laptop_total FROM quota_readings "
            "WHERE cycle_id = ? ORDER BY ts, rowid",
            (cycle.id,),
        )
        start = Anchor(cycle.started_at, cycle.quota, cycle.start_total)
        return [start, *(Anchor(datetime.fromisoformat(ts), rem, tot) for ts, rem, tot in rows)]

    def _total(self, ssid: str) -> int:
        data = self.data_manager.usage_data.get(ssid, {})
        return data.get("total_rx", 0) + data.get("total_tx", 0)

    # --- Renewing and readings ---

    def renew(
        self,
        ssid: str,
        quota: int | None = None,
        plan_days: int | None = None,
        started_at: datetime | None = None,
    ) -> RenewResult:
        """Start a new cycle, closing the open one. Raises ValueError on bad input.

        Renewing again within an hour replaces the cycle just created, so a typo
        doesn't leave a bogus entry in the history.
        """
        if ssid not in self.data_manager.usage_data:
            raise ValueError(f"Unknown network '{ssid}'. See: wifi-tracker networks")
        now = self._clock()
        if started_at and started_at > now:
            raise ValueError("The renewal date is in the future")

        with self.data_manager._write_transaction():
            replaced = self.current(ssid)
            corrected = replaced is not None and now - replaced.created_at < CORRECTION_WINDOW
            readings: list[Anchor] = []
            start_total = None
            if replaced and corrected:
                readings = self._anchors(replaced)[1:]
                quota = replaced.quota if quota is None else quota
                plan_days = plan_days or replaced.plan_days
                if started_at is None:
                    started_at, start_total = replaced.started_at, replaced.start_total
                self._conn.execute("DELETE FROM quota_readings WHERE cycle_id = ?", (replaced.id,))
                self._conn.execute("DELETE FROM quota_cycles WHERE id = ?", (replaced.id,))
                self._conn.execute(
                    "UPDATE quota_cycles SET ended_at = NULL, laptop_used = NULL, "
                    "home_used = NULL WHERE id = (SELECT id FROM quota_cycles WHERE ssid = ? "
                    "ORDER BY started_at DESC, id DESC LIMIT 1)",
                    (ssid,),
                )

            previous = self.current(ssid)
            if quota is None and previous:
                quota = previous.quota
            if quota is None:
                raise ValueError("The first renewal needs a size, e.g. 140GB")
            if quota <= 0:
                raise ValueError("The quota must be larger than zero")
            if plan_days is None:
                plan_days = previous.plan_days if previous else DEFAULT_PLAN_DAYS
            if not 1 <= plan_days <= 3660:
                raise ValueError("Plan days must be between 1 and 3660")
            if any(r.remaining > quota for r in readings):
                raise ValueError("The quota is smaller than a remaining amount you entered")

            if start_total is None:
                since = 0
                if started_at:
                    since = self._display._calculate_period_usage(
                        self.data_manager.usage_data[ssid],
                        custom_start_date=started_at,
                        custom_end_date=now,
                    )
                start_total = self._total(ssid) - since
            started_at = started_at or now

            if previous:
                last = self._anchors(previous)[-1].at
                if started_at <= last:
                    raise ValueError(
                        f"The renewal must be after {last:%Y-%m-%d %H:%M}, when the "
                        "last cycle started or was last updated"
                    )
                others = self._others_rate(ssid, now)[0]
                left, _ = self._left(previous, start_total, started_at, others)
                self._conn.execute(
                    "UPDATE quota_cycles SET ended_at = ?, laptop_used = ?, home_used = ? "
                    "WHERE id = ?",
                    (
                        started_at.isoformat(),
                        max(0, start_total - previous.start_total),
                        None if others is None else previous.quota - left,
                        previous.id,
                    ),
                )

            cycle_id = self._conn.execute(
                "INSERT INTO quota_cycles(ssid, started_at, created_at, quota, plan_days, "
                "start_total) VALUES(?,?,?,?,?,?)",
                (ssid, started_at.isoformat(), now.isoformat(), quota, plan_days, start_total),
            ).lastrowid
            self._conn.executemany(
                "INSERT INTO quota_readings(cycle_id, ts, remaining, laptop_total) VALUES(?,?,?,?)",
                [
                    (cycle_id, r.at.isoformat(), r.remaining, r.total)
                    for r in readings
                    if r.at >= started_at
                ],
            )

        *_, cycle = history = self.cycles(ssid)
        return RenewResult(
            cycle=cycle,
            previous=history[-2] if previous else None,
            corrected=corrected,
        )

    def add_reading(self, ssid: str, remaining: int) -> None:
        """Record the remaining quota reported by the provider."""
        cycle = self.current(ssid)
        if cycle is None:
            raise ValueError(f"No quota set. Start with: wifi-tracker renew '{ssid}' 140GB")
        if not 0 <= remaining <= cycle.quota:
            size = self._display.format_bytes(cycle.quota)
            raise ValueError(f"The remaining amount must be between 0 and your quota ({size})")
        self._conn.execute(
            "INSERT INTO quota_readings(cycle_id, ts, remaining, laptop_total) VALUES(?,?,?,?)",
            (cycle.id, self._clock().isoformat(), remaining, self._total(ssid)),
        )

    # --- Learning ---

    def _others_rate(self, ssid: str, now: datetime) -> tuple[float | None, int]:
        """Learn other devices' bytes per day from readings: (rate, samples used)."""
        used = weight = learned_days = 0.0
        samples = 0
        for cycle in self.cycles(ssid):
            anchors = self._anchors(cycle)
            prev = anchors[0]
            for reading in anchors[1:]:
                days = (reading.at - prev.at).total_seconds() / 86400
                if days < MIN_READING_GAP:
                    if prev is anchors[0]:
                        # Entered right after renewing: this is where the
                        # tracking starts, not usage within minutes.
                        prev = reading
                    continue
                home = prev.remaining - reading.remaining
                if home >= 0:  # an increase is a top-up, which says nothing about use
                    age = max(0.0, (now - reading.at).total_seconds() / 86400)
                    w = 0.5 ** (age / READING_HALF_LIFE)
                    used += w * (home - (reading.total - prev.total))
                    weight += w * days
                    learned_days += days
                    samples += 1
                prev = reading
        if learned_days < MIN_LEARNED_DAYS or weight <= 0:
            return None, 0
        return max(0.0, used / weight), samples

    def _history(self, ssid: str, now: datetime) -> tuple[list[date], list[float]]:
        """Complete days of laptop usage, skipping days without any quota left."""
        daily = self.data_manager.usage_data.get(ssid, {}).get("daily", {})
        today = now.date()
        known = [d for d in map(date.fromisoformat, daily) if d < today]
        if not known:
            return [], []

        empty: set[date] = set()
        for cycle in self.cycles(ssid):
            last = self._anchors(cycle)[-1]
            if last.remaining == 0:
                day = last.at.date() + timedelta(days=1)
                end = cycle.ended_at.date() if cycle.ended_at else today
                while day < end:
                    empty.add(day)
                    day += timedelta(days=1)

        day = max(min(known), today - timedelta(days=HISTORY_DAYS))
        days: list[date] = []
        values: list[float] = []
        while day < today:
            if day not in empty:
                record = daily.get(day.isoformat(), {})
                days.append(day)
                values.append(float(record.get("rx", 0) + record.get("tx", 0)))
            day += timedelta(days=1)
        return days, values

    def _model(self, ssid: str, days: list[date], values: list[float], now: datetime) -> str:
        """The network's current model, re-evaluated weekly."""
        stored: dict[str, Any] = {}
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (MODEL_KEY,)).fetchone()
        if row:
            with contextlib.suppress(ValueError, TypeError):
                stored = json.loads(row[0])
        entry = stored.get(ssid, {})
        name = entry.get("model", forecast.DEFAULT_MODEL)
        with contextlib.suppress(KeyError, ValueError):
            age = now - datetime.fromisoformat(entry["checked"])
            if timedelta(0) <= age < timedelta(days=MODEL_CHECK_DAYS):
                return name
        name = forecast.choose_model(days, values, name)
        stored[ssid] = {"model": name, "checked": now.isoformat()}
        with contextlib.suppress(sqlite3.Error):
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (MODEL_KEY, json.dumps(stored)),
            )
        return name

    # --- Status ---

    def _left(
        self, cycle: Cycle, total: int, now: datetime, others: float | None
    ) -> tuple[int, int]:
        """(estimated, measured) bytes left at a moment."""
        anchor = self._anchors(cycle)[-1]
        measured = max(0, anchor.remaining - max(0, total - anchor.total))
        days = max(0.0, (now - anchor.at).total_seconds() / 86400)
        return max(0, int(measured - (others or 0.0) * days)), measured

    @staticmethod
    def _run_out(left: float, now: datetime, rates: list[float], factor: float) -> datetime | None:
        """When `left` bytes are gone, given per-day rates starting today."""
        moment = now
        for rate in rates:
            midnight = datetime.combine(moment.date() + timedelta(days=1), time())
            span = (midnight - moment).total_seconds() / 86400
            use = rate * factor * span
            if use > 0 and use >= left:
                end = moment + timedelta(days=span * left / use, seconds=30)
                return end.replace(second=0, microsecond=0)
            left -= use
            moment = midnight
        return None

    def status(self, ssid: str) -> QuotaStatus | None:
        """Everything known about the network's open cycle, or None without one."""
        cycle = self.current(ssid)
        if cycle is None:
            return None
        now = self._clock()
        others, samples = self._others_rate(ssid, now)
        left, measured = self._left(cycle, self._total(ssid), now, others)

        days, values = self._history(ssid, now)
        model = self._model(ssid, days, values, now)
        future = [now.date() + timedelta(days=i) for i in range(MAX_FORECAST_DAYS)]
        laptop = forecast.predict(model, days, values, future)
        laptop_rate = sum(laptop[:7]) / 7
        rates = [p + (others or 0.0) for p in laptop]

        # Uncertainty: the laptop's from replaying history, the others' shrinking
        # as readings accumulate.
        tested = forecast.backtest(model, days, values)
        laptop_error = min(0.6, max(0.1, tested[1] if tested else 0.35)) * laptop_rate
        others_error = min(0.6, max(0.15, 0.6 / max(1, samples) ** 0.5)) * (others or 0.0)
        rate = laptop_rate + (others or 0.0)
        spread = (laptop_error**2 + others_error**2) ** 0.5 / rate if rate > 0 else 0.0

        days_left = (cycle.plan_end - now).total_seconds() / 86400
        anchors = self._anchors(cycle)
        return QuotaStatus(
            cycle=cycle,
            left=left,
            measured_left=measured,
            laptop_rate=laptop_rate,
            others_rate=others,
            last_reading=anchors[-1].at if len(anchors) > 1 else None,
            model=model,
            run_out=self._run_out(left, now, rates, 1.0),
            run_out_early=self._run_out(left, now, rates, 1 + spread),
            run_out_late=self._run_out(left, now, rates, 1 - spread),
            plan_end=cycle.plan_end,
            plan_ended=days_left <= 0,
            daily_budget=left / max(1.0, days_left) if days_left > 0 else None,
        )

    def exhausted(self, ssid: str) -> bool:
        """True when the quota is gone by measurement alone.

        Other devices' estimated use is left out because this decides whether
        apps are killed. After the plan's end it was probably renewed.
        """
        cycle = self.current(ssid)
        now = self._clock()
        if cycle is None or now >= cycle.plan_end:
            return False
        return self._left(cycle, self._total(ssid), now, None)[1] <= 0

    # --- Alerts ---

    def check_alerts(self, ssid: str) -> None:
        """Send the 80%, 100% and early run-out notifications, once per cycle each."""
        status = self.status(ssid)
        if status is None or status.plan_ended:
            return
        cycle = status.cycle
        percent = status.used_percent
        # Re-arm thresholds that a newer reading showed were not reached.
        sent = {a for a in cycle.alerts if not (a.isdigit() and percent < int(a))}
        counted = "" if status.others_rate is not None else " by this laptop alone"
        left = self._display.format_bytes(status.left)

        if percent >= 100:
            if "100" not in sent:
                notifier.send_notification(
                    "Quota Used Up",
                    f"The quota on {ssid} is used up{counted}. After renewing, run: "
                    "wifi-tracker renew",
                    Urgency.CRITICAL,
                )
            sent |= {"80", "100"}
        elif percent >= 80 and "80" not in sent:
            notifier.send_notification(
                "Quota Warning",
                f"{percent:.0f}% of the quota on {ssid} is used{counted}. {left} left.",
                Urgency.NORMAL,
            )
            sent.add("80")

        settled = self._clock() - cycle.started_at >= timedelta(days=1)
        if (
            "early" not in sent
            and settled
            and status.left > 0
            and status.run_out
            and status.run_out < status.plan_end - timedelta(days=1)
        ):
            budget = self._display.format_bytes(int(status.daily_budget or 0))
            notifier.send_notification(
                "Quota May Run Out Early",
                f"{ssid} may run out around {status.run_out:%b %d}; the plan ends "
                f"{status.plan_end:%b %d}. To last, use up to {budget} a day.",
                Urgency.NORMAL,
            )
            sent.add("early")

        if sent != cycle.alerts:
            self._conn.execute(
                "UPDATE quota_cycles SET alerts = ? WHERE id = ?",
                (",".join(sorted(sent)), cycle.id),
            )
