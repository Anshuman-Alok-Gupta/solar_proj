"""Background jobs (APScheduler, in-process): SEMS sync, weather sync and nightly ML.

The database is Neon free: it scales to zero after 5 idle minutes and compute is billed only
while it is awake (100 CU-hours a month). So the syncs run at fixed wall-clock times inside a
daytime window instead of on a free-running interval: SEMS every 15 min 06:00-19:30, weather
every hour 06:00-19:00, both once more at 20:45 (all Asia/Kolkata, configurable in
core/config.py). The 20:45 SEMS run is after sunset, so it stores today's daily row as complete
(sems/sync.day_finished: 30 min after sunset) and nightly ML at 21:00 trains on today and uses
today's total as yesterday's output (gen_lag1) for tomorrow's forecast. Runs that share a time execute one after the
other in one job (SEMS first), and all database jobs are serialised, so they share one database
wake-up. Daytime weather runs are chained to SEMS: a weather time that is not also a SEMS time is
dropped, so weather never wakes the database on its own while SEMS is scheduled.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

from app.core.config import Settings, get_settings

log = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None
_session_factory: Callable | None = None
_db_lock = threading.Lock()  # one database job at a time: jobs due together run back to back

STARTUP_DELAY_SECONDS = 90
SYNC_MISFIRE_GRACE_SECONDS = 600
SYNC_LOG_SOURCE = {"sems": "sems", "weather": "weather"}


# --- schedule arithmetic (pure, minutes after local midnight) ---


def parse_hhmm(value: str) -> int:
    h, m = value.split(":")
    return int(h) * 60 + int(m)


def window_times(start: str, end: str, step_seconds: int, extra: str = "") -> list[int]:
    """Every step from start to end (inclusive), plus the extra time if given."""
    step = max(1, step_seconds // 60)
    times = set(range(parse_hhmm(start), parse_hhmm(end) + 1, step))
    if extra:
        times.add(parse_hhmm(extra))
    return sorted(times)


def task_times(settings: Settings) -> dict[str, list[int]]:
    """Scheduled times per enabled sync task (SEMS first: it runs first when both are due)."""
    out: dict[str, list[int]] = {}
    window = (settings.sync_day_start, settings.sync_day_end)
    if settings.sems_sync_enabled and settings.sems_configured:
        out["sems"] = window_times(*window, settings.sems_sync_interval_seconds, settings.sync_evening_time)
    if settings.weather_sync_enabled:
        weather = window_times(
            settings.weather_day_start,
            settings.weather_day_end,
            settings.weather_sync_interval_seconds,
            settings.sync_evening_time,
        )
        if "sems" in out:  # chained: only at SEMS times, straight after it in the same job
            dropped = [t for t in weather if t not in out["sems"]]
            if dropped:
                log.warning(
                    "weather times %s are not SEMS times and are skipped (weather runs after SEMS only)",
                    ", ".join(f"{t // 60:02d}:{t % 60:02d}" for t in dropped),
                )
            weather = [t for t in weather if t in out["sems"]]
        if weather:
            out["weather"] = weather
    return out


def sync_plan(settings: Settings) -> dict[int, tuple[str, ...]]:
    """Time -> tasks due at that time, in run order."""
    plan: dict[int, list[str]] = {}
    for task, times in task_times(settings).items():
        for t in times:
            plan.setdefault(t, []).append(task)
    return {t: tuple(tasks) for t, tasks in sorted(plan.items())}


def times_trigger(times: Iterable[int], tz: str) -> BaseTrigger:
    """A trigger firing at exactly these local times every day (one cron per distinct minute)."""
    hours_by_minute: dict[int, set[int]] = {}
    for t in times:
        hours_by_minute.setdefault(t % 60, set()).add(t // 60)
    triggers = [
        CronTrigger(hour=",".join(str(h) for h in sorted(hours)), minute=m, timezone=tz)
        for m, hours in sorted(hours_by_minute.items())
    ]
    if not triggers:
        raise ValueError("no times to schedule")
    return triggers[0] if len(triggers) == 1 else OrTrigger(triggers)


def previous_slot(now: datetime, times: Iterable[int], tz: str) -> datetime:
    """The latest scheduled time at or before now (may be yesterday's last slot)."""
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    minute = local.hour * 60 + local.minute
    times = sorted(times)
    past = [t for t in times if t <= minute]
    day = local.date() if past else local.date() - timedelta(days=1)
    t = past[-1] if past else times[-1]
    return datetime.combine(day, time(t // 60, t % 60), tzinfo=zone)


def startup_due(last_success: datetime | None, now: datetime, times: Iterable[int], tz: str) -> bool:
    """Run a sync right after start only when a scheduled run was missed.

    True when there has never been a successful run, or the last one is older than the most
    recent scheduled time. A restart at night after the 20:45 run therefore does not wake the
    database for a sync; a restart that swallowed the 10:15 run does.
    """
    times = list(times)
    if not times:
        return False
    if last_success is None:
        return True
    return last_success < previous_slot(now, times, tz)


def describe_schedule(settings: Settings, task: str) -> str | None:
    """Human-readable schedule for the status pages, e.g. 'every 15 min 06:00-19:30 and 20:45 (Asia/Kolkata)'."""
    if task not in task_times(settings):
        return None
    if task == "sems":
        seconds, start, end = (
            settings.sems_sync_interval_seconds,
            settings.sync_day_start,
            settings.sync_day_end,
        )
    else:
        seconds = settings.weather_sync_interval_seconds
        start, end = settings.weather_day_start, settings.weather_day_end
    step = max(1, seconds // 60)
    every = f"{step // 60} h" if step % 60 == 0 else f"{step} min"
    text = f"every {every} {start}–{end}"
    if settings.sync_evening_time:
        text += f" and {settings.sync_evening_time}"
    return f"{text} ({settings.sync_timezone})"


# --- jobs ---


def _sems(db) -> None:
    from app.integrations.sems.sync import sync_all_sems_plants

    sync_all_sems_plants(db, mode="incremental")  # also backfills missing power curves


def _weather(db) -> None:
    from app.integrations.weather.sync import sync_weather_all_plants

    sync_weather_all_plants(db)


TASKS: dict[str, Callable] = {"sems": _sems, "weather": _weather}


def _sessions() -> Callable:
    if _session_factory is not None:
        return _session_factory
    from app.db.session import SessionLocal

    return SessionLocal


def run_tasks(tasks: Iterable[str]) -> None:
    """Run sync tasks one after the other; each gets its own session, closed afterwards."""
    with _db_lock:
        for name in tasks:
            with _sessions()() as db:
                try:
                    TASKS[name](db)
                except Exception:
                    log.exception("Scheduled %s sync failed", name)


def run_scheduled_sync(plan: dict[int, tuple[str, ...]], tz: str, now: datetime | None = None) -> None:
    """The periodic job: run whatever is due at the slot that just fired."""
    slot = previous_slot(now or datetime.now(UTC), plan, tz)
    run_tasks(plan[slot.hour * 60 + slot.minute])


def _run_ml_nightly() -> None:
    from app.ml.nightly import run_nightly_all

    with _db_lock, _sessions()() as db:
        try:
            for row in run_nightly_all(db):
                log.info("Nightly ML for plant %s: %s %s", row.plant_id, row.status.value, row.message)
        except Exception:
            log.exception("Nightly ML job failed")


def last_success(db, source: str) -> datetime | None:
    from sqlalchemy import func, select

    from app.db.models import SyncLog, SyncStatus

    # a partial run (e.g. SEMS stored the daily rows but today's power curve failed) still ran
    return db.scalar(
        select(func.max(SyncLog.started_at)).where(
            SyncLog.source == source, SyncLog.status.in_((SyncStatus.SUCCESS, SyncStatus.PARTIAL))
        )
    )


def startup_tasks(settings: Settings, now: datetime) -> list[str]:
    """Tasks whose last scheduled run was missed (read while the database is awake for startup)."""
    times = task_times(settings)
    if not times:
        return []
    try:
        with _sessions()() as db:
            return [
                task
                for task, ts in times.items()
                if startup_due(last_success(db, SYNC_LOG_SOURCE[task]), now, ts, settings.sync_timezone)
            ]
    except Exception:
        log.exception("Could not read the last sync times; syncing once after start")
        return list(times)


def build_scheduler(settings: Settings, *, now: datetime, run_at_start: list[str]) -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone="UTC")
    plan = sync_plan(settings)
    if plan:
        sched.add_job(
            run_scheduled_sync,
            times_trigger(plan, settings.sync_timezone),
            args=[plan, settings.sync_timezone],
            id="sync",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=SYNC_MISFIRE_GRACE_SECONDS,
        )
        for task in plan_tasks(plan):
            log.info("%s sync scheduled %s", task, describe_schedule(settings, task))
    if run_at_start:
        sched.add_job(
            run_tasks,
            "date",
            run_date=now + timedelta(seconds=STARTUP_DELAY_SECONDS),
            args=[run_at_start],
            id="startup_sync",
            misfire_grace_time=SYNC_MISFIRE_GRACE_SECONDS,
        )
        log.info("Missed scheduled run(s), syncing %s once after start", ", ".join(run_at_start))
    if settings.ml_nightly_enabled:
        sched.add_job(
            _run_ml_nightly,
            "cron",
            hour=settings.ml_nightly_hour,
            minute=0,
            timezone=settings.ml_nightly_timezone,
            id="ml_nightly",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3 * 3600,  # still runs if the instance was busy/asleep at the hour
        )
        log.info("Nightly ML scheduled at %02d:00 %s", settings.ml_nightly_hour, settings.ml_nightly_timezone)
    return sched


def plan_tasks(plan: dict[int, tuple[str, ...]]) -> list[str]:
    return list(dict.fromkeys(task for tasks in plan.values() for task in tasks))


def start_scheduler(session_factory: Callable | None = None) -> None:
    global _scheduler, _session_factory
    if _scheduler is not None:
        return
    if session_factory is not None:
        _session_factory = session_factory
    settings = get_settings()
    now = datetime.now(UTC)
    sched = build_scheduler(settings, now=now, run_at_start=startup_tasks(settings, now))
    sched.start()
    _scheduler = sched


def next_run(job_id: str):
    """Next scheduled run of a job (None when the scheduler or job is not running)."""
    job = _scheduler.get_job(job_id) if _scheduler is not None else None
    return job.next_run_time if job is not None else None


def stop_scheduler() -> None:
    global _scheduler, _session_factory
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
    _session_factory = None
