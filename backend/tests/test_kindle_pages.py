"""Kindle touch pages: Week / Savings / Health data, the panel-cleaning log and the page param."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services import kindle_pages as kp
from app.services import kindle_render
from tests.test_kindle import _device, _flat_day, _freeze, _plant_row, _png

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture()
def texts(monkeypatch):
    """Every string the renderer draws, in order."""
    drawn: list[str] = []
    original = kindle_render.Canvas.text

    def spy(self, x, y, s, *args, **kwargs):
        drawn.append(s)
        return original(self, x, y, s, *args, **kwargs)

    monkeypatch.setattr(kindle_render.Canvas, "text", spy)
    return drawn


@pytest.fixture(autouse=True)
def _fresh_cache():
    kindle_render.png_cache.clear()
    yield
    kindle_render.png_cache.clear()


def _noon() -> datetime:
    today = datetime.now(IST).date()
    return datetime.combine(today, datetime.min.time(), tzinfo=IST).replace(hour=12, minute=5)


def _live_until(db, pid, at: datetime, kwh: float = 5.0) -> None:
    """Today's readings every 5 min from 07:00 to ``at`` and a partial daily row."""
    from app.db.models import DataSource, EnergyReading
    from app.services.energy_store import upsert_daily_energy

    day = at.date()
    t = datetime.combine(day, datetime.min.time(), tzinfo=IST).replace(hour=7)
    while t <= at - timedelta(minutes=5):
        db.add(EnergyReading(plant_id=pid, ts=t.astimezone(UTC), power_w=1200.0, source=DataSource.SEMS_API))
        t += timedelta(minutes=5)
    upsert_daily_energy(
        db,
        [
            {
                "plant_id": pid,
                "date": day,
                "generation_kwh": kwh,
                "source": DataSource.SEMS_API,
                "is_complete": False,
            }
        ],
    )
    db.commit()


def _daily(db, pid, values: dict[date, float]) -> None:
    from app.db.models import DataSource
    from app.services.energy_store import upsert_daily_energy

    upsert_daily_energy(
        db,
        [
            {
                "plant_id": pid,
                "date": d,
                "generation_kwh": v,
                "source": DataSource.SEMS_API,
                "is_complete": True,
            }
            for d, v in values.items()
        ],
    )
    db.commit()


# --------------------------------------------------------------------------- week maths


def test_trend_compares_the_first_and_last_seven_days():
    assert kp.trend_pct([10.0] * 7 + [9.0] * 16 + [7.0] * 7) == pytest.approx(-30.0)
    assert kp.trend_pct([10.0] * 23 + [11.0] * 7) == pytest.approx(10.0)
    # missing days are skipped, but fewer than 3 days at either end gives no trend
    assert kp.trend_pct([None] * 5 + [10.0, 10.0] + [12.0] * 23) is None
    assert kp.trend_pct([10.0, None, 10.0, None, 10.0, None, None] + [9.0] * 23) == pytest.approx(-10.0)


def test_partial_day_uses_the_daily_total_times_the_curve_share():
    flat = _flat_day(7, 17)  # half of the energy made by 12:00
    assert kp.partial_day_kwh(12.0, flat, 12 * 60) == pytest.approx(6.0, abs=0.05)
    assert kp.partial_day_kwh(12.0, flat, 6 * 60) == 0.0
    assert kp.partial_day_kwh(None, flat, 12 * 60) == pytest.approx(5.0, abs=0.05)  # curve alone
    assert kp.partial_day_kwh(12.0, [], 12 * 60) is None


def test_this_week_against_the_same_time_last_week():
    fri = date(2026, 12, 4)
    assert fri.weekday() == 4
    mon = fri - timedelta(days=4)
    daily = {mon + timedelta(days=i): 10.0 for i in range(4)}  # Mon-Thu this week
    daily |= {mon - timedelta(days=7 - i): 12.0 for i in range(5)}  # Mon-Fri last week
    at = datetime(2026, 12, 4, 12, 0, tzinfo=IST)
    cmp_ = kp.week_compare(daily, fri, 5.0, _flat_day(7, 17), at)
    assert cmp_.this_week == pytest.approx(45.0)
    assert cmp_.last_week == pytest.approx(48.0 + 6.0, abs=0.05)
    assert cmp_.this_label == "Mon–Thu + today so far"
    assert cmp_.last_label == "Mon–Thu + Fri till 12:00"

    # a missing day is said, and last Friday without a curve is left out (and said)
    del daily[mon + timedelta(days=1)]
    cmp_ = kp.week_compare(daily, fri, 5.0, [], at)
    assert cmp_.this_week == pytest.approx(35.0) and cmp_.this_label.endswith("· 1 day missing")
    assert cmp_.last_week == pytest.approx(48.0) and "no curve for last Fri" in cmp_.last_label

    # Monday: only today so far
    cmp_ = kp.week_compare(daily, mon, 2.0, _flat_day(7, 17), at.replace(day=30, month=11))
    assert cmp_.this_week == 2.0 and cmp_.this_label == "today so far"
    assert cmp_.last_label == "Mon till 12:00"


def test_week_page_from_the_database_with_month_bars_and_the_install_month(
    client, auth, plant, db, monkeypatch, texts
):
    pid = plant["id"]
    noon = _noon()
    today = noon.date()
    install = today - timedelta(days=75)
    if install.day == 1:
        install += timedelta(days=1)
    client.patch(f"/api/plants/{pid}", headers=auth, json={"installation_date": install.isoformat()})
    values = {install + timedelta(days=i): 10.0 + (i % 5) for i in range((today - install).days)}
    values[today - timedelta(days=3)] = 4.0
    _daily(db, pid, values)
    _live_until(db, pid, noon)
    _freeze(monkeypatch, noon)

    snap = kindle_render.collect(db, _plant_row(db, pid), noon, page="week")
    p = snap.page_data
    assert isinstance(p, kp.WeekPage) and len(p.days) == 30
    assert p.days[-1][0] == today - timedelta(days=1) and p.days[0][0] == today - timedelta(days=30)
    assert p.lowest == (today - timedelta(days=3), 4.0) and p.best[1] == 14.0
    assert p.trend is not None
    months = [m for m, _, _ in p.months]
    assert months[-1] == today.replace(day=1) and p.months[-1][2] is True
    assert sum(1 for _, _, cur in p.months if cur) == 1
    if install.replace(day=1) in months:
        assert p.install_month == install.replace(day=1)
        assert p.install_note == f"* {install:%b} from {install.day} {install:%b} (install)"
    assert p.compare.this_week is not None and p.compare.this_label.endswith("today so far")

    texts.clear()
    kindle_render.draw(snap, battery=74, refresh="12:32")
    assert "LAST 30 DAYS" in texts and "BY MONTH" in texts and "Next 12:32" in texts
    assert any(t.endswith("kWh so far") for t in texts)
    assert "Today" not in texts and "NOW" not in texts  # not the Today page


# --------------------------------------------------------------------------- savings


def test_next_bill_reminder_wording():
    bill = SimpleNamespace(
        bill_month=date(2026, 10, 1), bill_date=date(2026, 10, 20), reading_to=date(2026, 10, 14)
    )
    kind, title, detail = kp.next_bill([bill], date(2026, 12, 4))
    assert kind == "due" and title == "Reminder: add the Nov bill (reading ~14 Nov)"
    assert detail == "Upload the PDF in the web app → Bills"
    kind, title, detail = kp.next_bill([bill], date(2026, 11, 2))
    assert kind == "ok" and title == "✓ October bill uploaded" and detail == "Next meter reading ~14 Nov"
    assert kp.next_bill([], date(2026, 12, 4))[:2] == ("none", "No electricity bill uploaded yet")


def test_savings_page_reuses_the_bills_overview(client, auth, plant, db, monkeypatch, texts):
    from app.services.bills import bills_overview
    from tests.test_bills import FAKE_CONSUMER, fake_bill_pdf

    pid = plant["id"]
    noon = _noon()
    _live_until(db, pid, noon)
    _freeze(monkeypatch, noon)

    # no bills: this month's tariff estimate, labelled as an estimate, and the upload reminder
    snap = kindle_render.collect(db, _plant_row(db, pid), noon, page="savings")
    s = snap.page_data
    assert s.measured is None and s.last_bill is None and s.month_estimate is not None
    assert s.next_kind == "none"
    texts.clear()
    kindle_render.draw(snap)
    assert "SAVED (ESTIMATE)" in texts and any(t.startswith("~₹") for t in texts)
    assert "No electricity bill uploaded yet" in texts and "LAST BILL" not in texts

    files = {"file": (f"EB2610{FAKE_CONSUMER}.pdf", fake_bill_pdf(), "application/pdf")}
    fields = client.post(f"/api/plants/{pid}/bills/parse", headers=auth, files=files).json()["fields"]
    assert client.post(f"/api/plants/{pid}/bills", headers=auth, json=fields).status_code == 201
    db.expire_all()
    p = _plant_row(db, pid)
    ov = bills_overview(db, p)
    bill, analysis = ov["bills"][-1]

    snap = kindle_render.collect(db, p, noon, page="savings")
    s = snap.page_data
    assert s.measured == ov["summary"]["to_date"]["measured"] and s.measured_bills == 1
    assert s.last_bill["saved"] == analysis["savings"] and s.last_bill["paid"] == analysis["actual_bill"]
    assert s.last_bill["without"] == analysis["without_solar"]["total"]
    assert s.last_bill["bought"] == bill.import_kwh and s.last_bill["sold"] == bill.export_kwh
    assert s.next_kind in ("ok", "due")
    texts.clear()
    kindle_render.draw(snap)
    assert "SAVED SO FAR" in texts and "LAST BILL" in texts and "NEXT BILL" in texts
    assert kindle_render.fmt_money(s.measured, "INR") in texts
    # what the house used in the bill period: from the grid + straight from the panels
    used, solar_used = analysis["consumption_kwh"], analysis["self_consumed_kwh"]
    assert s.last_bill["used"] == used and s.last_bill["solar_used"] == solar_used
    assert used == pytest.approx(bill.import_kwh + solar_used, abs=0.1)
    assert f"Used {used:.0f} units" in texts
    assert f"From grid {bill.import_kwh:.0f}" in texts or bill.import_kwh / used < 0.2
    assert any(t.startswith("Solar made ") and f"sold {bill.export_kwh:.0f}" in t for t in texts)

    # a bill without a generation figure falls back to bought vs sold
    s.last_bill["used"] = s.last_bill["solar_used"] = None
    texts.clear()
    kindle_render.draw(snap)
    assert "Grid this bill (units)" in texts and any(t.startswith("Bought ") for t in texts)


# --------------------------------------------------------------------------- health: performance check


def _month(index: list[float], gti: list[float] | None = None, start: date = date(2026, 11, 4)):
    """30 days: tilted irradiance falls 8 % over the month (the season); kWh = index x irradiance."""
    gti = gti or [6200 * (1 - 0.08 * i / 29) for i in range(30)]
    return [(start + timedelta(days=i), round(index[i] * g / 1000, 2), g) for i, g in enumerate(gti)]


def test_performance_normal_when_output_follows_the_sun():
    p = kp.performance_check(_month([2.5] * 30))
    assert p.verdict == "normal" and p.index_change_pct == pytest.approx(0, abs=0.5)
    assert p.season_change_pct < -3  # the season alone lowers output
    assert p.season[0] == pytest.approx(p.base_kwh, rel=0.05)
    assert all(v is not None for v in p.season)
    lines = kp.perf_lines(p, winter=True)
    assert lines[0].startswith("Clear-sky days:") and "−15%" in lines[1]


def test_performance_degraded_when_output_falls_faster_than_the_season():
    dust = [2.5 * (1 - 0.3 * i / 29) for i in range(30)]
    p = kp.performance_check(_month(dust))
    assert p.verdict == "degraded" and p.index_change_pct < -15
    assert p.kwh_change_pct < p.season_change_pct < 0
    lines = kp.perf_lines(p, winter=True)
    assert len(lines) == 3 and "Shorter winter days explain only" in lines[1] and "dust" in lines[2]
    assert f"{p.base_kwh:.1f} → ~{p.recent_kwh:.0f} kWh" in lines[0]


def test_performance_check_leaves_out_cloudy_days():
    gti = [6200 * (1 - 0.08 * i / 29) for i in range(30)]
    index = [2.5] * 30
    for i in (22, 24, 26, 27, 29):  # cloudy days with a poor kWh per irradiance
        gti[i] *= 0.4
        index[i] = 1.5
    days = _month(index, gti)
    clear = kp.clear_days(days)
    assert not clear & {days[i][0] for i in (22, 24, 26, 27, 29)}
    assert kp.performance_check(days).verdict == "normal"
    # with the same days counted as clear it would look degraded
    flat = _month(index, [6200.0] * 30)
    assert kp.performance_check(flat).verdict == "degraded"


def test_a_logged_cleaning_resets_the_baseline():
    index = [3.0] * 14 + [2.5] * 16  # a higher level early on, steady afterwards
    days = _month(index)
    assert kp.performance_check(days).verdict == "degraded"
    cleaned = days[5][0]  # the baseline becomes the 14 days after the cleaning
    p = kp.performance_check(days, cleaned_on=cleaned)
    assert p.verdict == "normal" and p.baseline_from == cleaned + timedelta(days=1)
    # a cleaning only days ago: not enough clear days since, said in plain words
    recent = kp.performance_check(days, cleaned_on=days[-3][0])
    assert recent.verdict == "unknown" and recent.reason.startswith("Cleaned ")
    # a cleaning before the window keeps the window's own start
    assert kp.performance_check(days, cleaned_on=days[0][0] - timedelta(days=5)).baseline_from == days[0][0]


def test_performance_check_without_irradiance():
    p = kp.performance_check([(date(2026, 11, 4) + timedelta(days=i), 10.0, None) for i in range(30)])
    assert p.verdict == "unknown" and p.reason
    assert kp.perf_lines(p, winter=False) == [p.reason]


# --------------------------------------------------------------------------- health: status rows


def test_health_rows_from_syncs_model_alerts_and_cleanings(db, plant, monkeypatch, texts):
    from app.db.models import (
        Anomaly,
        AnomalySeverity,
        AnomalyStatus,
        ModelVersion,
        PanelCleaning,
        SyncLog,
        SyncStatus,
    )

    pid = plant["id"]
    noon = _noon()
    today = noon.date()
    _live_until(db, pid, noon)
    at = (noon - timedelta(minutes=10)).astimezone(UTC)
    db.add_all(
        [
            SyncLog(plant_id=pid, source="sems", status=SyncStatus.SUCCESS, started_at=at, finished_at=at),
            SyncLog(plant_id=pid, source="weather", status=SyncStatus.FAILED, started_at=at, finished_at=at),
            ModelVersion(
                plant_id=pid,
                algorithm="gbr",
                version_tag="v1",
                is_active=True,
                trained_at=(noon - timedelta(hours=15)).astimezone(UTC),
                metrics={"test": {"mae": 0.74}},
                data_sources=["sems_api"],
            ),
            Anomaly(
                plant_id=pid,
                date=today,
                category="low",
                detector="t",
                severity=AnomalySeverity.LOW,
                status=AnomalyStatus.OPEN,
                title="x",
            ),
            Anomaly(
                plant_id=pid,
                date=today - timedelta(days=1),
                category="low",
                detector="t",
                severity=AnomalySeverity.LOW,
                status=AnomalyStatus.RESOLVED,
                title="y",
            ),
            PanelCleaning(plant_id=pid, cleaned_on=today - timedelta(days=12)),
        ]
    )
    db.commit()
    _freeze(monkeypatch, noon)

    snap = kindle_render.collect(db, _plant_row(db, pid), noon, page="health")
    rows = {r.label: r for r in snap.page_data.rows}
    assert list(rows) == ["Inverter", "SEMS sync", "Weather", "Forecast model", "Alerts", "Panels cleaned"]
    assert (rows["Inverter"].state, rows["Inverter"].tone) == ("Live", "ok")
    assert rows["Inverter"].detail.startswith("last reading ")
    assert rows["SEMS sync"].state == "OK" and rows["Weather"].state == "Failed"
    assert rows["Weather"].tone == "bad"
    assert rows["Forecast model"].state == "OK" and "±0.7 kWh" in rows["Forecast model"].detail
    assert rows["Alerts"].state == "1 open" and rows["Alerts"].tone == "bad"
    cleaned = today - timedelta(days=12)
    assert (
        rows["Panels cleaned"].state == f"{cleaned.day} {cleaned:%b}"
        and rows["Panels cleaned"].detail == "12 days ago"
    )

    texts.clear()
    kindle_render.draw(snap)
    assert "SYSTEM HEALTH" in texts and "Failed" in texts and "1 open" in texts

    # a model trained on demo data is never shown as a working forecast
    m = db.query(ModelVersion).filter_by(plant_id=pid).one()
    m.data_sources = ["synthetic"]
    db.commit()
    snap = kindle_render.collect(db, _plant_row(db, pid), noon, page="health")
    row = next(r for r in snap.page_data.rows if r.label == "Forecast model")
    assert row.state == "Demo data" and "±" not in row.detail


# --------------------------------------------------------------------------- missing data on every page


@pytest.mark.parametrize("page", ["week", "savings", "health"])
def test_every_page_renders_with_almost_no_data(db, plant, monkeypatch, texts, page):
    pid = plant["id"]
    noon = _noon()
    _live_until(db, pid, noon, kwh=1.0)  # nothing but today's readings
    _freeze(monkeypatch, noon)
    p = _plant_row(db, pid)
    p.tariff_import_per_kwh = None
    db.commit()

    snap = kindle_render.collect(db, p, noon, page=page)
    assert snap.page == page and snap.page_data is not None
    texts.clear()
    img = kindle_render.draw(snap, battery=50, refresh="12:32")
    assert img.size == (kindle_render.BASE_W, kindle_render.BASE_H)
    assert "Next 12:32" in texts
    if page == "week":
        assert "No daily data in the last 30 days" in texts and "BY MONTH" in texts  # today's month
    elif page == "savings":
        assert "No bills yet" in texts and "LAST BILL" not in texts
    else:
        assert "Performance check" in texts and "Panels cleaned" in texts
        assert "Try cleaning the panels. If this line jumps up, it was dust." not in texts


def test_no_data_at_all_and_night_ignore_the_page(db, plant, monkeypatch, texts):
    pid = plant["id"]
    noon = _noon()
    _freeze(monkeypatch, noon)
    snap = kindle_render.collect(db, _plant_row(db, pid), noon, page="week")
    assert snap.page_data is None and kindle_render.screen_kind(snap) == "calm"
    kindle_render.draw(snap)  # the "no data yet" screen, no crash

    _live_until(db, pid, noon)
    night = noon.replace(hour=22)
    _freeze(monkeypatch, night)
    snap = kindle_render.collect(db, _plant_row(db, pid), night, page="health")
    assert snap.page_data is None and kindle_render.screen_kind(snap) == "calm"
    texts.clear()
    kindle_render.draw(snap, battery=80)
    assert "SYSTEM HEALTH" not in texts and "Kindle battery 80%" in texts  # calm footer, no dots


def test_unknown_page_is_rejected(db, plant):
    with pytest.raises(ValueError):
        kindle_render.collect(db, _plant_row(db, plant["id"]), page="settings")


# --------------------------------------------------------------------------- endpoint: page param + cache key


def test_page_param_screen_header_and_cache_key(client, auth, plant, db, monkeypatch):
    pid = plant["id"]
    token = _device(client, auth, pid)["token"]
    noon = _noon()
    _live_until(db, pid, noon)
    _freeze(monkeypatch, noon)

    r = _png(client, token)
    assert r.status_code == 200 and r.headers["X-Page"] == "today" and r.headers["X-Screen"] == "pages"
    r = _png(client, token, page="week")
    assert r.headers["X-Page"] == "week" and r.headers["X-Cache"] == "miss"
    week = r.content
    r = _png(client, token, page="week")
    assert r.headers["X-Cache"] == "hit" and r.content == week and r.headers["X-Screen"] == "pages"
    for page in ("savings", "health"):
        r = _png(client, token, page=page)
        assert r.status_code == 200 and r.headers["X-Cache"] == "miss" and r.content != week
    assert _png(client, token, page="settings").status_code == 422
    # the offline copy is always the calm Today data, whatever page is asked for
    r = _png(client, token, page="week", layout="offline")
    assert r.headers["X-Page"] == "today" and r.headers["X-Screen"] == "calm"
    # unauthenticated stays 401 with a page
    assert _png(client, None, page="week").status_code == 401

    # at night every page is the calm screen: the Kindle ignores touches
    kindle_render.png_cache.clear()
    _freeze(monkeypatch, noon.replace(hour=22))
    r = _png(client, token, page="health")
    assert r.status_code == 200 and r.headers["X-Screen"] == "calm"


# --------------------------------------------------------------------------- panel-cleaning log API


def test_panel_cleaning_log_api(client, auth, plant):
    from tests.test_sharing import _invite

    pid = plant["id"]
    url = f"/api/plants/{pid}/panel-cleanings"
    assert client.get(url).status_code == 401
    assert client.post(url, json={}).status_code == 401

    r = client.post(url, headers=auth, json={})  # defaults to today
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["cleaned_on"] == datetime.now(IST).date().isoformat()
    # the same day again only updates the note
    r = client.post(
        url, headers=auth, json={"cleaned_on": first["cleaned_on"], "note": "after the dust storm"}
    )
    assert (
        r.status_code == 200 and r.json()["id"] == first["id"] and r.json()["note"] == "after the dust storm"
    )
    r = client.post(url, headers=auth, json={"cleaned_on": "2026-10-02"})
    assert r.status_code == 201
    future = (datetime.now(IST).date() + timedelta(days=2)).isoformat()
    assert client.post(url, headers=auth, json={"cleaned_on": future}).status_code == 422

    items = client.get(url, headers=auth).json()["items"]
    assert [i["cleaned_on"] for i in items] == [first["cleaned_on"], "2026-10-02"]  # newest first

    # viewers can read the log but not change it
    inv = _invite(client, auth, pid)
    tok = client.post(f"/api/invitations/{inv['token']}/accept", json={"password": "family-pass-1"}).json()
    viewer = {"Authorization": f"Bearer {tok['access_token']}"}
    assert client.get(url, headers=viewer).status_code == 200
    assert client.post(url, headers=viewer, json={}).status_code == 403
    assert client.delete(f"{url}/{first['id']}", headers=viewer).status_code == 403

    assert client.delete(f"{url}/{first['id']}", headers=auth).status_code == 204
    assert client.delete(f"{url}/{first['id']}", headers=auth).status_code == 404
    assert [i["cleaned_on"] for i in client.get(url, headers=auth).json()["items"]] == ["2026-10-02"]
