"""Scheduler: daytime sync window, 20:45 evening runs, configurable hours, startup-run rule."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app import scheduler as sch
from app.core.config import Settings

IST = ZoneInfo("Asia/Kolkata")


def _settings(**kw) -> Settings:
    base = {
        "sems_account": "a",
        "sems_password": "b",
        "sems_sync_enabled": True,
        "weather_sync_enabled": True,
    }
    return Settings(_env_file=None, **(base | kw))


def _hhmm(minutes) -> list[str]:
    return [f"{t // 60:02d}:{t % 60:02d}" for t in minutes]


def _fire_times(trigger, day: datetime) -> list[str]:
    """Every local HH:MM the trigger fires at on this IST day."""
    out, prev = [], None
    now = day - timedelta(seconds=1)
    end = day + timedelta(days=1)
    while True:
        nxt = trigger.get_next_fire_time(prev, now)
        if nxt is None or nxt >= end:
            return out
        out.append(nxt.astimezone(IST).strftime("%H:%M"))
        prev, now = nxt, nxt + timedelta(seconds=1)


def test_default_sems_times_daytime_window_plus_evening():
    times = sch.task_times(_settings())["sems"]
    hhmm = _hhmm(times)
    assert hhmm[0] == "06:00" and "19:30" in hhmm and hhmm[-1] == "20:45"
    day = [t for t in hhmm if t != "20:45"]
    assert len(day) == 55 and day[-1] == "19:30"  # every 15 min 06:00-19:30
    assert not [t for t in hhmm if "19:30" < t < "20:45" or t < "06:00" or t > "20:45"]


def test_default_weather_hourly_in_daylight_plus_evening():
    assert _hhmm(sch.task_times(_settings())["weather"]) == [
        *(f"{h:02d}:00" for h in range(6, 20)),  # 06:00 ... 19:00
        "20:45",
    ]


def test_weather_is_chained_to_sems_and_never_runs_alone_by_day():
    s = _settings()
    plan = sch.sync_plan(s)
    sems = set(sch.task_times(s)["sems"])
    for t, tasks in plan.items():
        if "weather" in tasks:
            # weather only at SEMS times, right after SEMS in the same job
            assert t in sems and tasks == ("sems", "weather"), _hhmm([t])
    weather_day = [t for t, tasks in plan.items() if "weather" in tasks and t < parse("20:00")]
    assert all(t % 60 == 0 for t in weather_day) and len(weather_day) == 14
    assert not any("weather" in plan.get(t, ()) for t in range(parse("19:01"), parse("20:45")))
    assert not any("weather" in plan.get(t, ()) for t in range(0, parse("06:00")))
    # a weather time that is not a SEMS time is dropped instead of waking the database alone
    odd = sch.task_times(_settings(weather_day_start="06:10", weather_sync_interval_seconds=3600))
    assert _hhmm(odd["weather"]) == ["20:45"]
    # without SEMS, weather keeps its own times
    alone = sch.task_times(_settings(sems_sync_enabled=False))
    assert len(alone["weather"]) == 15


def test_weather_job_runs_after_sems_at_the_hour(monkeypatch):
    calls = []
    monkeypatch.setattr(sch, "_session_factory", lambda: _NullSession())
    monkeypatch.setitem(sch.TASKS, "sems", lambda db: calls.append("sems"))
    monkeypatch.setitem(sch.TASKS, "weather", lambda db: calls.append("weather"))
    plan = sch.sync_plan(_settings())
    for h, m, want in [
        (11, 0, ["sems", "weather"]),
        (11, 15, ["sems"]),
        (19, 0, ["sems", "weather"]),
        (19, 30, ["sems"]),
    ]:
        calls.clear()
        sch.run_scheduled_sync(plan, "Asia/Kolkata", now=_ist(h, m).astimezone(UTC) + timedelta(seconds=2))
        assert calls == want, (h, m)


class _NullSession:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def parse(hhmm: str) -> int:
    return sch.parse_hhmm(hhmm)


def test_plan_runs_shared_times_together_sems_first():
    plan = sch.sync_plan(_settings())
    assert plan[6 * 60] == ("sems", "weather")
    assert plan[6 * 60 + 15] == ("sems",)
    assert plan[20 * 60 + 45] == ("sems", "weather")
    assert 21 * 60 not in plan  # 21:00 belongs to nightly ML


def test_trigger_fires_only_at_plan_times_in_ist():
    s = _settings()
    plan = sch.sync_plan(s)
    fired = _fire_times(sch.times_trigger(plan, s.sync_timezone), datetime(2026, 12, 1, tzinfo=IST))
    assert fired == _hhmm(plan)
    assert fired[0] == "06:00" and fired[-2:] == ["19:30", "20:45"]
    assert len(fired) == 56


def test_hours_are_configurable():
    s = _settings(
        sync_day_start="07:00",
        sync_day_end="17:00",
        sync_evening_time="",
        sems_sync_interval_seconds=1800,
        weather_sync_interval_seconds=7200,
        weather_day_start="07:00",
        weather_day_end="16:00",
    )
    t = sch.task_times(s)
    assert _hhmm(t["sems"])[0] == "07:00" and _hhmm(t["sems"])[-1] == "17:00" and len(t["sems"]) == 21
    assert _hhmm(t["weather"]) == ["07:00", "09:00", "11:00", "13:00", "15:00"]
    assert sch.describe_schedule(s, "sems") == "every 30 min 07:00–17:00 (Asia/Kolkata)"
    assert sch.describe_schedule(_settings(), "weather") == "every 1 h 06:00–19:00 and 20:45 (Asia/Kolkata)"


def test_disabled_tasks_are_not_scheduled():
    s = _settings(sems_sync_enabled=False)
    assert list(sch.task_times(s)) == ["weather"]
    assert sch.describe_schedule(s, "sems") is None
    assert sch.task_times(_settings(sems_password=None, weather_sync_enabled=False)) == {}


@pytest.mark.parametrize(
    "kw",
    [
        {"sync_day_start": "6am"},
        {"sync_day_end": "25:00"},
        {"sync_evening_time": "20:61"},
        {"sync_day_start": "19:00", "sync_day_end": "06:00"},
        {"weather_day_start": "18:00", "weather_day_end": "07:00"},
        {"weather_day_end": "7pm"},
    ],
)
def test_bad_hours_rejected(kw):
    with pytest.raises(ValidationError):
        _settings(**kw)


def test_hours_normalised():
    s = _settings(sync_day_start="6:00", sync_evening_time=" ")
    assert s.sync_day_start == "06:00" and s.sync_evening_time == ""


def _ist(h, m, day=1):
    return datetime(2026, 12, day, h, m, tzinfo=IST)


def test_previous_slot_wraps_to_yesterday():
    times = sch.task_times(_settings())["sems"]
    assert sch.previous_slot(_ist(10, 7), times, "Asia/Kolkata") == _ist(10, 0)
    assert sch.previous_slot(_ist(23, 30), times, "Asia/Kolkata") == _ist(20, 45)
    assert sch.previous_slot(_ist(5, 0, day=2), times, "Asia/Kolkata") == _ist(20, 45)
    assert sch.previous_slot(_ist(6, 0), times, "Asia/Kolkata") == _ist(6, 0)


@pytest.mark.parametrize(
    ("last", "now", "due"),
    [
        (None, _ist(10, 7), True),  # never synced
        (_ist(10, 0), _ist(10, 7), False),  # restart right after a run
        (_ist(9, 45), _ist(10, 7), True),  # the 10:00 run was missed
        (_ist(20, 45), _ist(23, 30), False),  # restart at night: no extra wake-up
        (_ist(20, 45), _ist(5, 0, day=2), False),
        (_ist(18, 0), _ist(23, 0), True),  # missed the 20:45 run that completes the day
    ],
)
def test_startup_run_only_when_a_slot_was_missed(last, now, due):
    times = sch.task_times(_settings())["sems"]
    assert (
        sch.startup_due(last.astimezone(UTC) if last else None, now.astimezone(UTC), times, "Asia/Kolkata")
        is due
    )


def test_build_scheduler_jobs():
    s = _settings(ml_nightly_enabled=True)
    now = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)
    sched = sch.build_scheduler(s, now=now, run_at_start=["sems"])
    ids = {j.id for j in sched.get_jobs()}
    assert ids == {"sync", "startup_sync", "ml_nightly"}
    start = sched.get_job("startup_sync")
    assert start.trigger.run_date == now + timedelta(seconds=sch.STARTUP_DELAY_SECONDS)
    assert start.args == (["sems"],)
    job = sched.get_job("sync")
    assert (
        job.coalesce and job.max_instances == 1 and job.misfire_grace_time == sch.SYNC_MISFIRE_GRACE_SECONDS
    )
    assert _fire_times(job.trigger, datetime(2026, 12, 1, tzinfo=IST))[-1] == "20:45"
    # no startup job when nothing was missed
    assert sch.build_scheduler(s, now=now, run_at_start=[]).get_job("startup_sync") is None


def test_startup_tasks_reads_last_success(db):
    from app.db.models import SyncLog, SyncStatus

    now = _ist(10, 7).astimezone(UTC)
    db.add(SyncLog(source="sems", status=SyncStatus.SUCCESS, started_at=_ist(10, 0)))
    db.add(SyncLog(source="weather", status=SyncStatus.SUCCESS, started_at=_ist(5, 0)))
    db.add(SyncLog(source="weather", status=SyncStatus.FAILED, started_at=_ist(9, 0)))
    db.commit()

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return db

        def __exit__(self, *exc):
            return False

    old = sch._session_factory
    sch._session_factory = _Factory()
    try:
        # SEMS ran at 10:00 (not due); weather's 09:00 run failed (due)
        assert sch.startup_tasks(_settings(), now) == ["weather"]
    finally:
        sch._session_factory = old


def test_scheduled_job_runs_due_tasks_in_order_one_session_each(monkeypatch):
    calls, sessions = [], []

    class _Session:
        def __enter__(self):
            sessions.append("open")
            return self

        def __exit__(self, *exc):
            sessions.append("close")
            return False

    monkeypatch.setattr(sch, "_session_factory", _Session)
    monkeypatch.setitem(sch.TASKS, "sems", lambda db: calls.append("sems"))

    def boom(db):
        calls.append("weather")
        raise RuntimeError("Open-Meteo down")

    monkeypatch.setitem(sch.TASKS, "weather", boom)
    plan = sch.sync_plan(_settings())
    sch.run_scheduled_sync(plan, "Asia/Kolkata", now=_ist(20, 45).astimezone(UTC))
    assert calls == ["sems", "weather"] and sessions == ["open", "close"] * 2
    calls.clear()
    sch.run_scheduled_sync(plan, "Asia/Kolkata", now=_ist(9, 15).astimezone(UTC) + timedelta(seconds=3))
    assert calls == ["sems"]
