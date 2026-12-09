"""Audit C-01: "change vs previous period" compares kWh per complete day over the same elapsed
days of both periods, and says "not enough data yet" instead of "Down 100%" on day 1."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.db.models import DataSource, Plant, ReportKind
from app.services import analytics as an
from app.services.energy_store import upsert_daily_energy
from app.services.report_pdf import _previous_text
from app.services.reports import NOT_ENOUGH_DATA, build_report


@pytest.fixture()
def p(db, plant):
    return db.get(Plant, plant["id"])


def _days(db, p, values: dict[date, float], *, partial: date | None = None):
    upsert_daily_energy(
        db,
        [
            {
                "plant_id": p.id,
                "date": d,
                "generation_kwh": v,
                "source": DataSource.SEMS_API,
                "is_complete": d != partial,
            }
            for d, v in values.items()
        ],
    )
    db.commit()


def _span(first: date, n: int, kwh: float) -> dict[date, float]:
    return {first + timedelta(days=i): kwh for i in range(n)}


def _report(db, p, monkeypatch, today: date, kind: ReportKind):
    monkeypatch.setattr(an, "plant_today", lambda plant: today)
    return build_report(db, p, kind)


def test_monday_weekly_report_has_nothing_to_compare(db, p, monkeypatch):
    mon = date(2026, 12, 7)
    _days(db, p, _span(mon - timedelta(days=7), 7, 20.0) | {mon: 3.0}, partial=mon)
    r = _report(db, p, monkeypatch, mon, ReportKind.WEEKLY)
    g = r["content"]["generation"]
    assert g["change_vs_previous_pct"] is None and g["comparison_note"] == NOT_ENOUGH_DATA
    assert "not enough data yet" in r["summary_text"] and "Down" not in r["summary_text"]
    assert _previous_text(g) == NOT_ENOUGH_DATA


def test_first_of_month_monthly_report_has_nothing_to_compare(db, p, monkeypatch):
    first = date(2026, 12, 1)
    _days(db, p, _span(date(2026, 11, 1), 30, 18.0) | {first: 2.5}, partial=first)
    g = _report(db, p, monkeypatch, first, ReportKind.MONTHLY)["content"]["generation"]
    assert g["change_vs_previous_pct"] is None and g["comparison_note"] == NOT_ENOUGH_DATA


def test_midweek_compares_the_same_finished_days(db, p, monkeypatch):
    wed = date(2026, 12, 9)
    prev_mon = date(2026, 11, 30)
    prev = {prev_mon: 18.0, prev_mon + timedelta(days=1): 18.0} | _span(prev_mon + timedelta(days=2), 5, 30.0)
    _days(db, p, prev | {date(2026, 12, 7): 20.0, date(2026, 12, 8): 22.0, wed: 5.0}, partial=wed)

    g = _report(db, p, monkeypatch, wed, ReportKind.WEEKLY)["content"]["generation"]
    # Mon+Tue this week (avg 21) vs Mon+Tue last week (avg 18); today's partial 5 kWh is left out
    assert g["previous_period"]["end"] == "2026-12-01" and g["previous_period"]["complete_days"] == 2
    assert g["previous_period"]["avg_daily_kwh"] == 18.0 and g["previous_period_total_kwh"] == 36.0
    assert g["change_vs_previous_pct"] == pytest.approx(16.7) and g["comparison_note"] is None
    assert _previous_text(g).startswith("+16.7% per day")


def test_midweek_evening_includes_today_once_complete(db, p, monkeypatch):
    wed = date(2026, 12, 9)
    prev_mon = date(2026, 11, 30)
    prev = {prev_mon: 18.0, prev_mon + timedelta(days=1): 18.0, prev_mon + timedelta(days=2): 30.0}
    _days(db, p, prev | {date(2026, 12, 7): 20.0, date(2026, 12, 8): 22.0, wed: 20.0})  # all complete

    g = _report(db, p, monkeypatch, wed, ReportKind.WEEKLY)["content"]["generation"]
    assert g["previous_period"]["end"] == "2026-12-02" and g["previous_period"]["complete_days"] == 3
    assert g["change_vs_previous_pct"] == pytest.approx(round((62 / 3 - 22) / 22 * 100, 1))


def test_month_with_missing_days_compares_per_complete_day(db, p, monkeypatch):
    today = date(2026, 12, 10)
    dec = {d: v for d, v in _span(date(2026, 12, 1), 9, 20.0).items() if d.day not in (4, 5)}
    nov = _span(date(2026, 11, 1), 9, 16.0) | _span(date(2026, 11, 10), 20, 40.0)
    _days(db, p, dec | nov | {today: 4.0}, partial=today)

    g = _report(db, p, monkeypatch, today, ReportKind.MONTHLY)["content"]["generation"]
    # 7 complete days averaging 20 vs Nov 1-9 averaging 16 (Nov 10 onward is not compared)
    assert g["previous_period"]["end"] == "2026-11-09" and g["previous_period"]["complete_days"] == 9
    assert g["change_vs_previous_pct"] == pytest.approx(25.0)


def test_past_period_compares_whole_periods(db, p, monkeypatch):
    _days(db, p, _span(date(2026, 10, 1), 31, 10.0) | _span(date(2026, 11, 1), 30, 12.0))
    monkeypatch.setattr(an, "plant_today", lambda plant: date(2026, 12, 9))
    g = build_report(db, p, ReportKind.MONTHLY, anchor=date(2026, 11, 15))["content"]["generation"]
    assert g["previous_period"] == {
        "start": "2026-10-01",
        "end": "2026-10-30",  # same number of days as November
        "complete_days": 30,
        "avg_daily_kwh": 10.0,
    }
    assert g["change_vs_previous_pct"] == pytest.approx(20.0)


def test_previous_period_without_data(db, p, monkeypatch):
    _days(db, p, _span(date(2026, 12, 1), 5, 20.0))
    g = _report(db, p, monkeypatch, date(2026, 12, 6), ReportKind.MONTHLY)["content"]["generation"]
    assert g["change_vs_previous_pct"] is None
    assert g["comparison_note"] == "no complete days in the previous period"


def test_pdf_text_for_reports_saved_before_the_change():
    assert _previous_text({"change_vs_previous_pct": -12.0, "previous_period": {}}) == "-12.0%"
    assert _previous_text({"change_vs_previous_pct": None}) == "-"
