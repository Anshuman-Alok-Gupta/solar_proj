"""Audit H-08: the evening SEMS run stores today as complete, so the 21:00 nightly forecast for
tomorrow has today's output as gen_lag1 (the same way every training row has its previous day)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.db.models import DailyEnergy, DataSource, Plant
from app.integrations.sems import sync as sems_sync
from app.integrations.sems.adapter import statistics_to_daily_rows
from app.ml.features import build_training_frame
from app.ml.inference import _feature_matrix, _history, observed_weather
from tests.conftest import seed_days

IST = ZoneInfo("Asia/Kolkata")
TODAY_KWH = 23.4


def _stats(days_kwh: dict) -> dict:
    return {
        "dataList": [
            {
                "item": "proSystemTotalStats",
                "statisticsList": [{"date": d.isoformat(), "val": v} for d, v in days_kwh.items()],
            }
        ]
    }


class StatsSems:
    """Fake SEMS client: yesterday and today in the daily statistics, nothing else of note."""

    def __init__(self, days_kwh: dict):
        self.days_kwh = days_kwh

    def list_stations(self):
        return [{"id": "st-1", "productionTotal": 1000.0, "productionToday": TODAY_KWH}]

    def station_devices(self, sid):
        return [{"sn": "SN0", "deviceType": "INVERTER", "status": 1, "model": "GW"}]

    def station_flow(self, sid):
        return {"consumFlag": False, "pAc": 0, "refreshTime": None}

    def station_statistics(self, *a, **k):
        return _stats(self.days_kwh)

    def power_curve(self, *a, **k):
        return []

    def device_telemetry(self, *a, **k):
        return [{"factors": [{"code": "pAc", "data": 0}]}]

    def device_telecounting(self, *a, **k):
        return [{"factors": [{"code": "proPvStatsTotal", "data": 1000.0}]}]

    def close(self):
        pass


# --------------------------------------------------------------------------- adapter


def test_adapter_marks_today_complete_only_when_told():
    today = datetime(2026, 12, 9).date()
    stats = _stats({today - timedelta(days=1): 20.0, today: TODAY_KWH})
    kw = dict(plant_id=1, today_local=today, has_meter=False, sync_log_id=None)

    yday, tday = statistics_to_daily_rows(stats, **kw)
    assert yday["is_complete"] and "partial_day" not in yday["quality_flags"]
    assert not tday["is_complete"] and "partial_day" in tday["quality_flags"]

    _, tday = statistics_to_daily_rows(stats, **kw, today_complete=True)
    assert tday["is_complete"] and "partial_day" not in tday["quality_flags"]


# --------------------------------------------------------------------------- day_finished


def _plant(lat=18.5, lon=73.8) -> Plant:
    return Plant(name="P", capacity_kw=5, timezone="Asia/Kolkata", latitude=lat, longitude=lon)


@pytest.mark.parametrize(
    ("hhmm", "finished"),
    [((12, 0), False), ((17, 45), False), ((18, 45), True), ((20, 45), True), ((23, 59), True)],
)
def test_day_finished_after_sunset_margin(hhmm, finished):
    # mid-December at 18.5 N 73.8 E: sunset ~18:00 IST, so the day is over from ~18:30
    now = datetime(2026, 12, 9, *hhmm, tzinfo=IST)
    assert sems_sync.day_finished(_plant(), now) is finished


def test_day_finished_without_location_uses_1830_plus_margin():
    p = _plant(lat=None, lon=None)
    assert not sems_sync.day_finished(p, datetime(2026, 12, 9, 18, 59, tzinfo=IST))
    assert sems_sync.day_finished(p, datetime(2026, 12, 9, 19, 0, tzinfo=IST))
    # an aware UTC time is read in the plant's zone (15:15 UTC = 20:45 IST)
    assert sems_sync.day_finished(p, datetime(2026, 12, 9, 15, 15, tzinfo=UTC))


# --------------------------------------------------------------------------- sync + nightly frame


@pytest.fixture()
def orm_plant(db, plant):
    return db.get(Plant, plant["id"])


def _today_row(db, p: Plant, today):
    return db.scalar(
        select(DailyEnergy).where(
            DailyEnergy.plant_id == p.id,
            DailyEnergy.date == today,
            DailyEnergy.source == DataSource.SEMS_API,
        )
    )


def _run(db, p, monkeypatch, *, evening: bool):
    today = sems_sync._plant_today(p)
    monkeypatch.setattr(sems_sync, "day_finished", lambda plant, now=None: evening)
    row = sems_sync.run_sems_sync(
        db, p, mode="incremental", client=StatsSems({today - timedelta(days=1): 20.0, today: TODAY_KWH})
    )
    assert row.details["today_complete"] is evening
    return today


def test_midday_sync_leaves_today_partial(db, orm_plant, monkeypatch):
    today = _run(db, orm_plant, monkeypatch, evening=False)
    r = _today_row(db, orm_plant, today)
    assert r.generation_kwh == TODAY_KWH and not r.is_complete and "partial_day" in r.quality_flags


def test_evening_sync_completes_today_and_a_later_run_still_updates_it(db, orm_plant, monkeypatch):
    today = _run(db, orm_plant, monkeypatch, evening=True)
    r = _today_row(db, orm_plant, today)
    assert r.is_complete and "partial_day" not in r.quality_flags
    # SEMS revises the total later the same evening: the row follows it
    monkeypatch.setattr(sems_sync, "day_finished", lambda plant, now=None: True)
    sems_sync.run_sems_sync(db, orm_plant, mode="incremental", client=StatsSems({today: 24.0}))
    db.expire_all()
    r = _today_row(db, orm_plant, today)
    assert r.generation_kwh == 24.0 and r.is_complete


@pytest.mark.parametrize("evening", [True, False])
def test_nightly_frame_has_todays_output_as_gen_lag1(db, orm_plant, monkeypatch, evening):
    today = sems_sync._plant_today(orm_plant)
    seed_days(db, orm_plant.id, n=30, start=today - timedelta(days=30))  # complete up to yesterday
    _run(db, orm_plant, monkeypatch, evening=evening)

    hist = _history(db, orm_plant)
    weather = observed_weather(db, orm_plant)
    tomorrow = today + timedelta(days=1)
    X = _feature_matrix(hist, weather, [tomorrow], orm_plant.latitude, ["gen_lag1", "gen_lag2"])
    if evening:
        assert X.loc[tomorrow, "gen_lag1"] == pytest.approx(TODAY_KWH)
        # training reads the same rows the same way: today is a target whose lag is yesterday
        daily = hist.assign(is_complete=True)
        train = build_training_frame(daily, weather, orm_plant.latitude).set_index("date")
        assert train.loc[today, "generation_kwh"] == pytest.approx(TODAY_KWH)
        assert train.loc[today, "gen_lag1"] == pytest.approx(X.loc[tomorrow, "gen_lag2"])
    else:
        assert X.loc[tomorrow, "gen_lag1"] != X.loc[tomorrow, "gen_lag1"]  # NaN: today not known yet
