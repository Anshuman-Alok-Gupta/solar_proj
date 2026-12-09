"""SEMS sync with a fake client: the live snapshot survives a broken telecounting endpoint."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db.models import DailyEnergy, EnergyReading, Plant, SyncStatus, User
from app.integrations.sems.client import SemsApiError, SemsRateLimitError
from app.integrations.sems.sync import run_sems_sync


class FakeSems:
    def __init__(self, counters_error: Exception | None = None, devices: int = 1):
        self.counters_error = counters_error
        self.n_devices = devices

    def list_stations(self):
        return [{"id": "st-1", "productionTotal": 1234.5, "productionToday": 12, "installedPower": 5}]

    def station_devices(self, sid):
        return [
            {"sn": f"SN{i}", "deviceType": "INVERTER", "status": 1, "model": "GW"}
            for i in range(self.n_devices)
        ]

    def station_flow(self, sid):
        return {"consumFlag": False, "pAc": 2.5, "refreshTime": None}

    def station_statistics(self, *a, **k):
        return {}

    def power_curve(self, *a, **k):
        return []

    def device_telemetry(self, *a, **k):
        return [{"factors": [{"code": "pAc", "data": 2.5}, {"code": "Temperature", "data": 41}]}]

    def device_telecounting(self, *a, **k):
        if self.counters_error:
            raise self.counters_error
        return [
            {
                "factors": [
                    {"code": "proPvStatsTotal", "data": 1234.4},
                    {"code": "proPvStatsToday", "data": 11.9},
                ]
            }
        ]

    def close(self):
        pass


@pytest.fixture()
def sems_plant(db):
    owner = User(email="o@example.com", hashed_password="x", is_active=True)
    db.add(owner)
    db.commit()
    p = Plant(owner_id=owner.id, name="P", capacity_kw=5, timezone="Asia/Kolkata")
    db.add(p)
    db.commit()
    return p


def _readings(db, plant):
    return list(db.scalars(select(EnergyReading).where(EnergyReading.plant_id == plant.id)))


def test_counters_ok(db, sems_plant):
    row = run_sems_sync(db, sems_plant, client=FakeSems())
    assert row.status == SyncStatus.SUCCESS and "snapshot_note" not in row.details
    (r,) = _readings(db, sems_plant)
    assert r.cumulative_energy_kwh == 1234.4 and r.power_w == 2500


def test_broken_counters_fall_back_to_station_totals(db, sems_plant):
    err = SemsApiError("device counters: SEMS error A0400: bad request", code="A0400")
    row = run_sems_sync(db, sems_plant, client=FakeSems(counters_error=err))
    assert row.status == SyncStatus.SUCCESS
    assert "A0400" in row.details["snapshot_note"] and "station totals" in row.details["snapshot_note"]
    (r,) = _readings(db, sems_plant)
    assert r.cumulative_energy_kwh == 1234.5 and r.power_w == 2500 and r.temperature_c == 41
    assert row.details["snapshot"][0]["eday_kwh"] == 12


def test_broken_counters_with_several_inverters_keep_power_only(db, sems_plant):
    err = SemsApiError("device counters: SEMS error A0400: bad request", code="A0400")
    row = run_sems_sync(db, sems_plant, client=FakeSems(counters_error=err, devices=2))
    assert row.status == SyncStatus.SUCCESS and "no energy counters" in row.details["snapshot_note"]
    rs = _readings(db, sems_plant)
    assert len(rs) == 2 and all(r.cumulative_energy_kwh is None and r.power_w == 2500 for r in rs)


def test_rate_limit_on_counters_still_fails_the_run(db, sems_plant):
    row = run_sems_sync(db, sems_plant, client=FakeSems(counters_error=SemsRateLimitError("rate limit", 600)))
    assert row.status == SyncStatus.FAILED and row.details["retry_after_seconds"] == 600


# --------------------------------------------------------------------------- audit H-02


class CurveFailSems(FakeSems):
    """Daily statistics for yesterday and today; today's power-curve request fails."""

    def __init__(self, curve_error: Exception):
        super().__init__()
        self.curve_error = curve_error
        self.curve_calls = 0

    def station_statistics(self, *a, **k):
        from app.integrations.sems.sync import _plant_today

        today = _plant_today(self.plant)
        return {
            "dataList": [
                {
                    "item": "proSystemTotalStats",
                    "statisticsList": [
                        {"date": (today - timedelta(days=1)).isoformat(), "val": 20.5},
                        {"date": today.isoformat(), "val": 9.5},
                    ],
                }
            ]
        }

    def power_curve(self, *a, **k):
        self.curve_calls += 1
        raise self.curve_error


def _daily(db, plant):
    return {
        r.date: r.generation_kwh
        for r in db.scalars(select(DailyEnergy).where(DailyEnergy.plant_id == plant.id))
    }


def test_today_curve_failure_keeps_daily_rows_and_snapshot(db, sems_plant):
    client = CurveFailSems(SemsApiError("power curve: SEMS error R0001: system busy", code="R0001"))
    client.plant = sems_plant
    row = run_sems_sync(db, sems_plant, mode="incremental", client=client)

    assert row.status == SyncStatus.PARTIAL
    assert "today's power curve" in row.error and "R0001" in row.error
    assert "R0001" in row.details["curves"]["stopped"] and client.curve_calls == 1
    db.expire_all()
    assert sorted(_daily(db, sems_plant).values()) == [9.5, 20.5]  # committed despite the failure
    (r,) = _readings(db, sems_plant)  # the live snapshot was still taken
    assert r.cumulative_energy_kwh == 1234.4 and r.power_w == 2500
    assert "power curves for 0 day(s)" in row.message and "1 live reading(s)" in row.message


def test_rate_limit_on_curves_fails_the_run_but_keeps_daily_rows(db, sems_plant):
    client = CurveFailSems(SemsRateLimitError("rate limit", 600))
    client.plant = sems_plant
    row = run_sems_sync(db, sems_plant, mode="incremental", client=client)
    assert row.status == SyncStatus.FAILED and row.details["retry_after_seconds"] == 600
    db.expire_all()
    assert len(_daily(db, sems_plant)) == 2 and _readings(db, sems_plant) == []


def test_partial_sems_run_counts_as_a_run_for_startup_catch_up(db, sems_plant):
    from app.scheduler import last_success

    client = CurveFailSems(SemsApiError("busy", code="R0001"))
    client.plant = sems_plant
    row = run_sems_sync(db, sems_plant, mode="incremental", client=client)
    assert row.status == SyncStatus.PARTIAL and last_success(db, "sems") == row.started_at
