from datetime import UTC, date, datetime

from sqlalchemy import select

from app.db.models import DailyEnergy, DataSource, EnergyReading, Plant, User
from app.services.energy_store import upsert_daily_energy, upsert_energy_readings


def _plant(db) -> Plant:
    u = User(email="t@example.com", hashed_password="x")
    db.add(u)
    db.flush()
    p = Plant(owner_id=u.id, name="p", timezone="UTC")
    db.add(p)
    db.commit()
    return p


def test_daily_upsert_source_precedence(db):
    p = _plant(db)
    d = date(2026, 10, 1)
    r = upsert_daily_energy(
        db, [{"plant_id": p.id, "date": d, "generation_kwh": 10.0, "source": DataSource.SYNTHETIC}]
    )
    assert r == {"inserted": 1, "updated": 0, "skipped": 0}
    # import overrides synthetic
    r = upsert_daily_energy(
        db, [{"plant_id": p.id, "date": d, "generation_kwh": 11.0, "source": DataSource.CSV_IMPORT}]
    )
    assert r["updated"] == 1
    # API overrides import
    r = upsert_daily_energy(
        db, [{"plant_id": p.id, "date": d, "generation_kwh": 12.0, "source": DataSource.SEMS_API}]
    )
    assert r["updated"] == 1
    # import must NOT override API
    r = upsert_daily_energy(
        db, [{"plant_id": p.id, "date": d, "generation_kwh": 1.0, "source": DataSource.CSV_IMPORT}]
    )
    assert r["skipped"] == 1
    db.commit()
    row = db.scalar(select(DailyEnergy).where(DailyEnergy.plant_id == p.id, DailyEnergy.date == d))
    assert row.generation_kwh == 12.0 and row.source == DataSource.SEMS_API
    # same source overwrites itself (revised value)
    upsert_daily_energy(
        db, [{"plant_id": p.id, "date": d, "generation_kwh": 12.5, "source": DataSource.SEMS_API}]
    )
    db.commit()
    db.refresh(row)
    assert row.generation_kwh == 12.5


def test_reading_upsert_dedupes_null_inverter(db):
    p = _plant(db)
    ts = datetime(2026, 10, 1, 6, 0, tzinfo=UTC)
    rows = [
        {"plant_id": p.id, "inverter_id": None, "ts": ts, "power_w": 100.0, "source": DataSource.CSV_IMPORT}
    ]
    assert upsert_energy_readings(db, rows)["inserted"] == 1
    rows = [
        {"plant_id": p.id, "inverter_id": None, "ts": ts, "power_w": 120.0, "source": DataSource.CSV_IMPORT}
    ]
    assert upsert_energy_readings(db, rows)["updated"] == 1
    db.commit()
    all_rows = db.scalars(select(EnergyReading).where(EnergyReading.plant_id == p.id)).all()
    assert len(all_rows) == 1 and all_rows[0].power_w == 120.0


def test_uploaded_report_and_sems_curve_give_one_reading_per_slot(db):
    """An uploaded SEMS report (no inverter) and the SEMS power curve (with inverter) cover the
    same 5-minute slots; readers keep one reading per slot, the SEMS one, without deleting data."""
    from datetime import timedelta

    from app.db.models import Inverter
    from app.ml.anomaly import detect_intraday_fluctuations
    from app.services import analytics

    p = _plant(db)
    p.capacity_kw = 5.0
    inv = Inverter(plant_id=p.id, serial_number="SN1", source=DataSource.SEMS_API)
    db.add(inv)
    db.commit()
    day = date(2026, 11, 11)
    start = datetime(2026, 11, 11, 6, 0, tzinfo=UTC)
    slots = [start + timedelta(minutes=5 * i) for i in range(120)]
    imported = [
        {
            "plant_id": p.id,
            "ts": t,
            "power_w": 2000.0 + i,
            "energy_kwh": 0.17,
            "source": DataSource.CSV_IMPORT,
        }
        for i, t in enumerate(slots)
    ]
    # SEMS covers all but the last two slots
    sems = [
        {
            "plant_id": p.id,
            "inverter_id": inv.id,
            "ts": t,
            "power_w": 2100.0,
            "energy_kwh": 0.175,
            "source": DataSource.SEMS_API,
        }
        for t in slots[:-2]
    ]
    upsert_energy_readings(db, imported)
    upsert_energy_readings(db, sems)
    db.commit()
    assert len(db.scalars(select(EnergyReading).where(EnergyReading.plant_id == p.id)).all()) == 238  # kept

    readings = analytics.intraday(db, p, day)["readings"]
    assert len(readings) == 120 and len({r["ts"] for r in readings}) == 120
    assert [r["source"] for r in readings[:-2]] == ["sems_api"] * 118
    assert [r["source"] for r in readings[-2:]] == ["csv_import"] * 2  # only the upload has these

    swings = detect_intraday_fluctuations(db, p, day)
    assert swings["readings"] == 120 and swings["step_minutes"] == 5.0
