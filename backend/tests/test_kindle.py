"""Kindle e-ink dashboard: device tokens, the PNG endpoint, renderer and cache."""

from __future__ import annotations

import hashlib
import io
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from app.services import kindle_render
from tests.conftest import seed_days

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def _fresh_cache():
    # plant ids restart in every test, so the module-level cache must not leak between tests
    kindle_render.png_cache.clear()
    yield
    kindle_render.png_cache.clear()


@pytest.fixture()
def texts(monkeypatch):
    """Every string the renderer draws, in order (lets tests check content without OCR)."""
    drawn: list[str] = []
    original = kindle_render.Canvas.text

    def spy(self, x, y, s, *args, **kwargs):
        drawn.append(s)
        return original(self, x, y, s, *args, **kwargs)

    monkeypatch.setattr(kindle_render.Canvas, "text", spy)
    return drawn


def _device(client, auth, pid, name="Kitchen Kindle"):
    r = client.post(f"/api/plants/{pid}/kindle/devices", headers=auth, json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def _png(client, token, **params):
    headers = {"X-Device-Token": token} if token is not None else {}
    headers.update(params.pop("headers", {}))
    return client.get("/api/kindle/dashboard.png", headers=headers, params=params)


def _plant_row(db, pid):
    from app.db.models import Plant

    return db.get(Plant, pid)


# --------------------------------------------------------------------------- tokens & auth


def test_device_token_is_hashed_listed_used_and_revoked(client, auth, plant, db):
    from app.db.models import KindleDevice

    pid = plant["id"]
    dev = _device(client, auth, pid)
    token = dev["token"]
    assert token.startswith("kd_") and len(token) > 40 and dev["status"] == "active"

    row = db.get(KindleDevice, dev["id"])
    assert row.token_sha256 == hashlib.sha256(token.encode()).hexdigest()
    assert token not in (row.token_sha256, row.name) and row.last_seen_at is None

    listed = client.get(f"/api/plants/{pid}/kindle/devices", headers=auth).json()["items"]
    assert [d["name"] for d in listed] == ["Kitchen Kindle"] and "token" not in listed[0]

    r = _png(client, token)
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    db.expire_all()
    assert db.get(KindleDevice, dev["id"]).last_seen_at is not None
    assert client.get(f"/api/plants/{pid}/kindle/devices", headers=auth).json()["items"][0]["last_seen_at"]

    assert client.delete(f"/api/plants/{pid}/kindle/devices/{dev['id']}", headers=auth).status_code == 204
    assert _png(client, token).status_code == 403
    listed = client.get(f"/api/plants/{pid}/kindle/devices", headers=auth).json()["items"]
    assert listed[0]["status"] == "revoked"


def test_dashboard_rejects_missing_invalid_and_misused_tokens(client, auth, plant):
    pid = plant["id"]
    token = _device(client, auth, pid)["token"]
    assert _png(client, None).status_code == 401
    assert _png(client, "").status_code == 401
    assert _png(client, "kd_not-a-real-token").status_code == 401
    # a token in the query string is not accepted
    assert client.get("/api/kindle/dashboard.png", params={"token": token}).status_code == 401
    # the device token is not a login: no access to any other API
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get(f"/api/plants/{pid}/analytics/summary", headers=bearer).status_code == 401
    assert client.get(f"/api/plants/{pid}/kindle/devices", headers=bearer).status_code == 401
    assert _png(client, token, rotate=45).status_code == 422
    assert _png(client, token, w=50).status_code == 422


def test_token_is_bound_to_one_plant(client, auth, plant, texts):
    pid = plant["id"]
    other = client.post(
        "/api/plants", headers=auth, json={"name": "Other roof", "timezone": "Asia/Kolkata"}
    ).json()
    token = _device(client, auth, pid)["token"]
    other_dev = _device(client, auth, other["id"])

    assert _png(client, token, plant_id=other["id"]).status_code == 403
    assert _png(client, token, plant_id=pid).status_code == 200
    assert "Test plant" in texts and "Other roof" not in texts
    # a device of one plant cannot be revoked through another plant's URL
    r = client.delete(f"/api/plants/{pid}/kindle/devices/{other_dev['id']}", headers=auth)
    assert r.status_code == 404
    assert _png(client, other_dev["token"]).status_code == 200


def test_only_owner_or_editor_manage_device_tokens(client, auth, plant):
    pid = plant["id"]
    inv = client.post(
        f"/api/plants/{pid}/invitations", headers=auth, json={"email": "fam@example.com", "role": "viewer"}
    ).json()
    r = client.post(f"/api/invitations/{inv['token']}/accept", json={"password": "family-pass-1"})
    member = {"Authorization": f"Bearer {r.json()['access_token']}"}
    dev = _device(client, auth, pid)

    # viewer: no listing, creating or revoking
    assert client.get(f"/api/plants/{pid}/kindle/devices", headers=member).status_code == 403
    assert client.post(f"/api/plants/{pid}/kindle/devices", headers=member, json={}).status_code == 403
    assert client.delete(f"/api/plants/{pid}/kindle/devices/{dev['id']}", headers=member).status_code == 403

    uid = client.get(f"/api/plants/{pid}/members", headers=auth).json()["members"][0]["user_id"]
    client.patch(f"/api/plants/{pid}/members/{uid}", headers=auth, json={"role": "editor"})
    assert client.get(f"/api/plants/{pid}/kindle/devices", headers=member).status_code == 200
    assert client.post(f"/api/plants/{pid}/kindle/devices", headers=member, json={}).status_code == 201
    assert client.delete(f"/api/plants/{pid}/kindle/devices/{dev['id']}", headers=member).status_code == 204

    # once removed from the plant, no access at all
    client.delete(f"/api/plants/{pid}/members/{uid}", headers=auth)
    assert client.post(f"/api/plants/{pid}/kindle/devices", headers=member, json={}).status_code == 403
    assert client.get(f"/api/plants/{pid}/kindle/devices", headers=member).status_code == 403


# --------------------------------------------------------------------------- image


def _ihdr(png: bytes) -> tuple[int, int, int, int]:
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR"
    w, h = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    return w, h, png[24], png[25]  # bit depth, colour type (0 = greyscale)


def test_png_is_8bit_grayscale_of_requested_size(client, auth, plant, db):
    seed_days(db, plant["id"], n=20)
    token = _device(client, auth, plant["id"])["token"]

    r = _png(client, token)
    assert _ihdr(r.content) == (1072, 1448, 8, 0)
    img = Image.open(io.BytesIO(r.content))
    assert img.mode == "L" and img.size == (1072, 1448)
    # only the 16 e-ink grey levels, and mostly white paper
    assert set(img.getdata()) <= {17 * i for i in range(16)}
    assert sum(1 for v in img.getdata() if v == 255) > 0.6 * 1072 * 1448

    assert _ihdr(_png(client, token, w=600, h=800).content)[:2] == (600, 800)
    # landscape layout rotated for a portrait framebuffer
    assert _ihdr(_png(client, token, w=1448, h=1072, rotate=90).content)[:2] == (1072, 1448)


def test_render_with_no_data_says_so(client, auth, plant, db, texts):
    snap = kindle_render.collect(db, _plant_row(db, plant["id"]))
    assert not snap.has_data and snap.today_kwh is None and snap.curve == [] and snap.forecast is None
    texts.clear()
    png = kindle_render.to_png(kindle_render.draw(snap, battery=55))
    assert "No data yet" in texts and "Kindle battery 55%" in texts
    assert Image.open(io.BytesIO(png)).size == (1072, 1448)

    token = _device(client, auth, plant["id"])["token"]
    texts.clear()
    assert _png(client, token).status_code == 200 and "No data yet" in texts


def test_synthetic_data_is_never_shown_as_real(db, plant, texts):
    from app.db.models import DataSource
    from app.services.energy_store import upsert_daily_energy

    today = datetime.now(IST).date()
    upsert_daily_energy(
        db,
        [
            {
                "plant_id": plant["id"],
                "date": today - timedelta(days=i),
                "generation_kwh": 99.9,
                "source": DataSource.SYNTHETIC,
                "is_complete": True,
            }
            for i in range(5)
        ],
    )
    db.commit()
    snap = kindle_render.collect(db, _plant_row(db, plant["id"]))
    assert not snap.has_data and snap.month_kwh is None
    kindle_render.draw(snap)
    assert "No data yet" in texts and not any("99.9" in t for t in texts)


def _seed_today(db, pid, *, reading_age_min: int, kwh: float = 12.3):
    from app.db.models import DataSource, EnergyReading
    from app.services.energy_store import upsert_daily_energy

    now = datetime.now(UTC)
    today = now.astimezone(IST).date()
    upsert_daily_energy(
        db,
        [
            {
                "plant_id": pid,
                "date": today,
                "generation_kwh": kwh,
                "source": DataSource.SEMS_API,
                "is_complete": False,
            }
        ],
    )
    start = datetime.combine(today, datetime.min.time(), tzinfo=IST).astimezone(UTC)
    last = now - timedelta(minutes=reading_age_min)
    ts = start
    while ts <= last:
        db.add(EnergyReading(plant_id=pid, ts=ts, power_w=2500.0, source=DataSource.SEMS_API))
        ts += timedelta(minutes=5)
    if ts - timedelta(minutes=5) != last:
        db.add(EnergyReading(plant_id=pid, ts=last, power_w=2500.0, source=DataSource.SEMS_API))
    db.commit()


def test_freshness_flag_and_now_power(db, plant):
    seed_days(db, plant["id"], n=10)
    _seed_today(db, plant["id"], reading_age_min=3)
    p = _plant_row(db, plant["id"])
    snap = kindle_render.collect(db, p)
    assert snap.today_kwh == 12.3 and snap.today_is_partial
    assert not snap.stale and snap.now_kw == pytest.approx(2.5)

    from app.db.models import DataSource, EnergyReading

    # readings stopped 2 h ago, seen in daylight (13:00): a real gap, flagged
    db.query(EnergyReading).delete()
    db.add(
        EnergyReading(
            plant_id=p.id,
            ts=datetime.now(UTC) - timedelta(hours=2),
            power_w=2500.0,
            source=DataSource.SEMS_API,
        )
    )
    db.commit()
    one_pm = datetime.now(IST).replace(hour=13, minute=0)
    snap = kindle_render.collect(db, p, one_pm)
    assert snap.stale and not snap.asleep and snap.now_kw is None and snap.reading_age_min >= 119


def test_day_and_night_screens(db, plant, texts):
    from app.db.models import Anomaly, AnomalySeverity, Forecast  # anomalies exist but are not shown

    pid = plant["id"]
    seed_days(db, pid, n=10)
    _seed_today(db, pid, reading_age_min=2)
    today = datetime.now(IST).date()
    db.add(
        Forecast(
            plant_id=pid,
            target_date=today + timedelta(days=1),
            predicted_kwh=21.34,
            lower_kwh=17.2,
            upper_kwh=24.6,
            weather_input_kind="forecast",
        )
    )
    for i in range(3):
        db.add(
            Anomaly(
                plant_id=pid,
                date=today - timedelta(days=i + 1),
                category=f"c{i}",
                detector="t",
                severity=AnomalySeverity.MEDIUM,
                title=f"Problem {i}",
            )
        )
    db.commit()
    p = _plant_row(db, pid)

    noon = datetime.combine(today, datetime.min.time(), tzinfo=IST).replace(hour=12)
    snap = kindle_render.collect(db, p, noon)
    assert not snap.night and snap.forecast["predicted_kwh"] == 21.34 and not hasattr(snap, "alerts")
    # this month's savings come from the tariff service (plant fixture: 8/kWh flat, no meter)
    assert snap.month_kwh and snap.month_savings == pytest.approx(snap.month_kwh * 8, abs=0.05)
    texts.clear()
    kindle_render.draw(snap, battery=80, refresh="12:30")
    assert "TODAY SO FAR" in texts and "12.3" in texts and "21.3" in texts
    assert "Next refresh 12:30" in texts and not any("Problem" in t or "alert" in t.lower() for t in texts)

    evening = noon.replace(hour=21)
    snap = kindle_render.collect(db, p, evening)
    assert snap.night and not snap.predawn
    texts.clear()
    kindle_render.draw(snap)
    assert "GENERATED TODAY" in texts and "TOTAL GENERATED" in texts and "Next update 06:00" in texts
    assert "Tomorrow's forecast" in texts and "12.3" in texts
    # total = every real daily row (10 seeded days + today), labelled with where it starts
    assert snap.lifetime_kwh == pytest.approx(kindle_render.analytics.summary(db, p)["lifetime_kwh"])
    assert kindle_render.fmt_kwh(snap.lifetime_kwh) in texts
    assert f"Since {snap.data_since.day} {snap.data_since:%b %Y}" in texts


def test_forecast_from_synthetic_trained_model_is_hidden(db, plant):
    from app.db.models import Forecast, ModelVersion

    pid = plant["id"]
    seed_days(db, pid, n=10)
    mv = ModelVersion(plant_id=pid, algorithm="rf", version_tag="t", data_sources=["csv_import", "synthetic"])
    db.add(mv)
    db.flush()
    tomorrow = datetime.now(IST).date() + timedelta(days=1)
    db.add(
        Forecast(
            plant_id=pid,
            model_version_id=mv.id,
            target_date=tomorrow,
            predicted_kwh=20,
            weather_input_kind="forecast",
        )
    )
    db.commit()
    noon = datetime.now(IST).replace(hour=12)
    snap = kindle_render.collect(db, _plant_row(db, pid), noon)
    assert snap.forecast is None and "demo" in snap.forecast_hidden_reason


# --------------------------------------------------------------------------- cache & helpers


def test_png_is_cached_per_plant_for_five_minutes(client, auth, plant, monkeypatch):
    calls = []
    real = kindle_render.render_dashboard

    def counting(*args, **kwargs):
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(kindle_render, "render_dashboard", counting)
    token = _device(client, auth, plant["id"])["token"]
    first = _png(client, token)
    second = _png(client, token)
    assert first.headers["x-cache"] == "miss" and second.headers["x-cache"] == "hit"
    assert first.content == second.content and len(calls) == 1
    # a second device of the same plant shares the cached image
    other = _device(client, auth, plant["id"], name="Hall")["token"]
    assert _png(client, other).headers["x-cache"] == "hit" and len(calls) == 1
    # different battery / size renders anew
    assert _png(client, token, headers={"X-Battery": "87%"}).headers["x-cache"] == "miss"
    assert len(calls) == 2 and calls[-1]["battery"] == 87
    assert first.headers["cache-control"] == "no-store"
    # revoked tokens are refused even while the image is cached
    dev_id = client.get(f"/api/plants/{plant['id']}/kindle/devices", headers=auth).json()["items"][0]["id"]
    client.delete(f"/api/plants/{plant['id']}/kindle/devices/{dev_id}", headers=auth)
    assert _png(client, token).status_code == 403


def test_cache_expires_and_is_bounded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(kindle_render.time, "monotonic", lambda: clock[0])
    cache = kindle_render.PngCache(ttl_seconds=300, max_entries=2)
    cache.put((1,), b"a")
    clock[0] += 299
    assert cache.get((1,)) == b"a"
    clock[0] += 2
    assert cache.get((1,)) is None
    cache.put((1,), b"a")
    cache.put((2,), b"b")
    cache.put((3,), b"c")
    assert cache.get((1,)) is None and cache.get((3,)) == b"c"


def test_next_refresh_schedule_and_sun_times():
    def at(h, m):
        return datetime(2026, 11, 28, h, m, tzinfo=IST)

    expected = {
        (0, 10): "06:00",
        (5, 59): "06:00",
        (6, 0): "06:15",
        (13, 44): "13:45",
        (13, 45): "14:00",
        (19, 29): "19:30",
        (19, 30): "21:00",
        (20, 59): "21:00",
        (21, 0): "06:00",
        (23, 50): "06:00",
    }
    for (h, m), nxt in expected.items():
        assert kindle_render.next_refresh(at(h, m)) == nxt, (h, m)

    rise, sett = kindle_render.sun_times(date(2026, 11, 28), 18.52, 73.86, IST)  # Pune
    assert (rise.hour, sett.hour) == (6, 17) and 40 <= rise.minute <= 59 and 50 <= sett.minute <= 59
    assert kindle_render.sun_times(date(2026, 12, 21), 78.2, 15.6, ZoneInfo("UTC")) is None  # polar night


def test_formatting():
    assert kindle_render.fmt_money(123456.4, "INR") == "₹1,23,456"
    assert kindle_render.fmt_money(3254.6, "INR") == "₹3,255"
    assert kindle_render.fmt_money(999, "INR") == "₹999"
    assert kindle_render.fmt_money(1234567, "EUR") == "EUR 1,234,567"
    assert kindle_render.fmt_kwh(17.44) == "17.4" and kindle_render.fmt_kwh(486.2) == "486"
    assert kindle_render.fmt_kwh(1234.6) == "1,235"
    assert kindle_render.fmt_age(130) == "2 h 10 min" and kindle_render.fmt_age(4000) == "2 days"


def test_inverter_asleep_after_dark_is_not_flagged_stale(db, plant, texts):
    from app.db.models import DataSource, EnergyReading

    pid = plant["id"]
    seed_days(db, pid, n=5)
    p = _plant_row(db, pid)
    today = datetime.now(IST).date()
    y_sunset = kindle_render.sun_times(today - timedelta(days=1), p.latitude, p.longitude, IST)[1]
    early = datetime.combine(today, datetime.min.time(), tzinfo=IST).replace(hour=5, minute=30)

    # readings stopped at yesterday's sunset (inverter offline at night): calm message, no alarm
    db.add(
        EnergyReading(
            plant_id=pid, ts=y_sunset - timedelta(minutes=15), power_w=0.0, source=DataSource.SEMS_API
        )
    )
    db.commit()
    snap = kindle_render.collect(db, p, early)
    assert snap.night and snap.predawn and snap.asleep and not snap.stale and snap.now_kw is None
    texts.clear()
    kindle_render.draw(snap)
    assert f"Inverter asleep since {snap.last_reading_at:%H:%M}" in texts
    assert not any("STALE" in t for t in texts) and "Final value not synced yet" not in texts

    # readings that stopped in the middle of yesterday are still a real gap
    db.query(EnergyReading).delete()
    noon_y = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=IST).replace(hour=12)
    db.add(EnergyReading(plant_id=pid, ts=noon_y, power_w=2000.0, source=DataSource.SEMS_API))
    db.commit()
    snap = kindle_render.collect(db, p, early)
    assert snap.stale and not snap.asleep


def test_inverter_asleep_window():
    d = datetime(2026, 11, 28, tzinfo=IST)
    rise, sett = d.replace(hour=6, minute=49), d.replace(hour=17, minute=57)
    prev = (d - timedelta(days=1)).replace(hour=17, minute=57)
    asleep = kindle_render.inverter_asleep
    assert asleep(d.replace(hour=17, minute=40), d.replace(hour=23, minute=45), rise, sett, prev)
    assert not asleep(d.replace(hour=13), d.replace(hour=23, minute=45), rise, sett, prev)
    assert asleep(
        prev - timedelta(minutes=10), d.replace(hour=8, minute=0), rise, sett, prev
    )  # sunrise + 71 min
    assert not asleep(prev - timedelta(minutes=10), d.replace(hour=9, minute=0), rise, sett, prev)
    assert not asleep(d.replace(hour=11), d.replace(hour=14), rise, sett, prev)  # daytime gap


def test_header_status_never_overlaps_the_date():
    """Regression: 'Inverter asleep · last reading yesterday 18:20' ran into 'Sun 29 Nov'."""
    now = datetime(2026, 11, 29, 0, 0, tzinfo=IST)  # widest weekday/month combos are similar
    base = {"plant_name": "Gupta's Home rooftop", "now_local": now, "has_data": True, "night": True}
    cases = [
        {"asleep": True, "last_reading_at": now - timedelta(hours=5, minutes=40), "reading_age_min": 340},
        {"stale": True, "reading_age_min": 9 * 60 + 59},
        {"stale": True, "reading_age_min": 4000},
        {"reading_age_min": 44},
    ]
    for extra in cases:
        c = kindle_render.Canvas(kindle_render.BASE_W, kindle_render.BASE_H)
        drawn = []
        orig_text = c.text

        def spy(x, y, s, size, bold=False, anchor="ls", fill=0, _o=orig_text, drawn=drawn):
            drawn.append((x, y, s, size, bold, anchor))
            return _o(x, y, s, size, bold, anchor, fill)

        c.text = spy
        kindle_render._header(c, kindle_render.Snapshot(**base, **extra))
        date_left = kindle_render.R - c.width(kindle_render._date_label(now), 36)
        for x, y, s, size, bold, anchor in drawn:
            if y == 156 and anchor == "ls":
                pad = size * 0.35 * 2 if s.startswith("STALE") else 0
                assert x + c.width(s, size, bold) + pad < date_left, (s, size)


def test_no_live_data_in_daylight_shows_the_calm_screen(db, plant, texts):
    """Inverter or SEMS not reporting during the day: today so far + total, no alarm styling."""
    from app.db.models import DataSource, EnergyReading

    pid = plant["id"]
    seed_days(db, pid, n=10)
    _seed_today(db, pid, reading_age_min=3)
    db.query(EnergyReading).delete()
    db.add(
        EnergyReading(
            plant_id=pid, ts=datetime.now(UTC) - timedelta(hours=2), power_w=0.0, source=DataSource.SEMS_API
        )
    )
    db.commit()
    one_pm = datetime.now(IST).replace(hour=13, minute=0)
    snap = kindle_render.collect(db, _plant_row(db, pid), one_pm)
    assert snap.stale and not snap.night and kindle_render.calm(snap)
    texts.clear()
    kindle_render.draw(snap, battery=90, refresh="13:15")
    assert "GENERATED TODAY SO FAR" in texts and "TOTAL GENERATED" in texts and "12.3" in texts
    assert any(t.startswith("No live data since") for t in texts)
    assert not any("STALE" in t for t in texts)
    # the next update is only 15 min away: no big "Next update" line, no chart
    assert not any(t.startswith("Next update") for t in texts) and "No power readings today yet" not in texts
    assert "Kindle battery 90%" in texts


def test_offline_copy_for_when_the_kindle_cannot_connect(client, auth, plant, db, texts):
    seed_days(db, plant["id"], n=10)
    _seed_today(db, plant["id"], reading_age_min=3)
    token = _device(client, auth, plant["id"])["token"]

    texts.clear()
    live = _png(client, token, headers={"X-Battery": "80"})
    assert live.status_code == 200 and "Kindle battery 80%" in texts

    texts.clear()
    off = _png(client, token, layout="offline", headers={"X-Battery": "80"})
    assert off.status_code == 200 and off.headers["x-cache"] == "miss" and off.content != live.content
    assert "Not connected · showing the last data" in texts
    assert any(t.startswith("Data from ") for t in texts) and "TOTAL GENERATED" in texts
    # battery and next update would be out of date by the time the copy is shown
    assert not any(t.startswith(("Kindle battery", "Next update", "Next refresh", "Updated")) for t in texts)
    assert Image.open(io.BytesIO(off.content)).size == (1072, 1448)

    assert _png(client, token, layout="night").status_code == 422


def test_bill_status_reminder_and_uploaded():
    from types import SimpleNamespace

    def bill(month, bill_date=None, reading_to=None):
        return SimpleNamespace(bill_month=month, bill_date=bill_date, reading_to=reading_to)

    status = kindle_render.bill_status
    assert status([], date(2026, 11, 29)) == ("none", "No electricity bill uploaded yet")
    oct_bill = bill(date(2026, 10, 1), bill_date=date(2026, 10, 20))
    # the November bill is expected about a month after the October one
    assert status([oct_bill], date(2026, 11, 19)) == ("ok", "October bill uploaded")
    assert status([oct_bill], date(2026, 11, 20)) == ("due", "November bill not uploaded yet")
    nov_bill = bill(date(2026, 11, 1), bill_date=date(2026, 11, 21))
    assert status([oct_bill, nov_bill], date(2026, 11, 29)) == ("ok", "November bill uploaded")
    # no bill date: 5 days after the meter reading; December rolls over to January
    dec_bill = bill(date(2026, 12, 1), reading_to=date(2026, 12, 14))
    assert status([dec_bill], date(2027, 1, 18)) == ("ok", "December bill uploaded")
    assert status([dec_bill], date(2027, 1, 19)) == ("due", "January bill not uploaded yet")
    # 31 Jan + one month = 28 Feb
    jan_bill = bill(date(2027, 1, 1), bill_date=date(2027, 1, 31))
    assert status([jan_bill], date(2027, 2, 28)) == ("due", "February bill not uploaded yet")


def test_savings_come_from_uploaded_bills(client, auth, plant, db, texts):
    from tests.test_bills import FAKE_CONSUMER, fake_bill_pdf

    pid = plant["id"]
    client.patch(f"/api/plants/{pid}", headers=auth, json={"tariff_export_per_kwh": 2.82})
    seed_days(db, pid, n=40, start=date(2026, 9, 10))
    _seed_today(db, pid, reading_age_min=3)
    p = _plant_row(db, pid)

    # no bills yet: this month's tariff estimate, and a reminder on the calm screen
    snap = kindle_render.collect(db, p)
    assert snap.saved_to_date is None and snap.bill_status[0] == "none"

    files = {"file": (f"EB2610{FAKE_CONSUMER}.pdf", fake_bill_pdf(), "application/pdf")}
    fields = client.post(f"/api/plants/{pid}/bills/parse", headers=auth, files=files).json()["fields"]
    assert client.post(f"/api/plants/{pid}/bills", headers=auth, json=fields).status_code == 201
    db.expire_all()

    from app.services.bills import bills_overview

    to_date = bills_overview(db, p)["summary"]["to_date"]
    noon = datetime.now(IST).replace(hour=12, minute=0)
    snap = kindle_render.collect(db, p, noon)
    assert snap.saved_to_date == to_date["total"] and snap.saved_measured == to_date["measured"]
    assert snap.bill_status[0] in ("ok", "due") and "bill" in snap.bill_status[1]

    texts.clear()
    kindle_render.draw(snap, refresh="12:15")
    money = kindle_render.fmt_money(to_date["total"], "INR")
    assert "SAVED SO FAR" in texts and money in texts and "SAVED (ESTIMATE)" not in texts
    assert any("from bills" in t for t in texts)

    # calm screen: saved so far in the month line, and the bill status line
    snap.night = True
    texts.clear()
    kindle_render.draw(snap, refresh="06:00")
    assert any(t.startswith("This month") and f"saved so far {money}" in t for t in texts)
    kind, text = snap.bill_status
    expected = f"✓ {text}" if kind == "ok" else f"Reminder: {text}"
    assert expected in texts
