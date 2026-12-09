"""Kindle Explore mode: state + tap mapping, compare modes, zoom, cursor, shadow band, month grid,
the explore.png endpoint (auth, 204s, cache) and the plant-events log."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.services import kindle_explore as ke
from app.services import kindle_render
from tests.test_kindle import _add_readings, _device, _plant_row

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=IST)  # "today" = Thu 10 Dec 2026


@pytest.fixture()
def texts(monkeypatch):
    drawn: list[str] = []
    original = kindle_render.Canvas.text

    def spy(self, x, y, s, *args, **kwargs):
        drawn.append(s)
        return original(self, x, y, s, *args, **kwargs)

    monkeypatch.setattr(kindle_render.Canvas, "text", spy)
    return drawn


@pytest.fixture(autouse=True)
def _fresh_cache():
    ke.png_cache.clear()
    yield
    ke.png_cache.clear()


def _sine(
    peak_w: float, start_h: float = 7.0, end_h: float = 17.5, step: int = 5
) -> list[tuple[float, float]]:
    a, b = start_h * 60, end_h * 60
    return [
        (float(m), peak_w * math.sin(math.pi * (m - a) / (b - a))) for m in range(int(a), int(b) + 1, step)
    ]


def _seed_day(
    db,
    pid,
    day: date,
    kwh: float,
    peak_w: float = 2000.0,
    gti: float | None = 5000.0,
    readings=True,
    complete=True,
):
    from app.db.models import DataSource, WeatherDaily, WeatherKind
    from app.services.energy_store import upsert_daily_energy

    upsert_daily_energy(
        db,
        [
            {
                "plant_id": pid,
                "date": day,
                "generation_kwh": kwh,
                "source": DataSource.SEMS_API,
                "is_complete": complete,
            }
        ],
    )
    if readings:
        _add_readings(db, pid, day, _sine(peak_w))
    if gti is not None:
        db.add(
            WeatherDaily(
                plant_id=pid,
                date=day,
                kind=WeatherKind.OBSERVED,
                source="test",
                gti_sum_wh_m2=gti,
                cloud_cover_mean=10,
                precipitation_sum=0,
            )
        )
    db.commit()


def _cleaning(db, pid, day: date):
    from app.db.models import PanelCleaning

    db.add(PanelCleaning(plant_id=pid, cleaned_on=day))
    db.commit()


def _event(db, pid, day: date, text: str):
    from app.db.models import PlantEvent

    db.add(PlantEvent(plant_id=pid, happened_on=day, text=text))
    db.commit()


# --------------------------------------------------------------------------- state


def test_state_header_round_trip_parse_and_clamp():
    s = ke.State("day", date(2026, 12, 7), "cleaning", "day", 690)
    assert s.header() == "view=day&date=2026-12-07&compare=cleaning&zoom=day&cursor=11:30"
    assert (
        ke.State("day", date(2026, 12, 7)).header()
        == "view=day&date=2026-12-07&compare=none&zoom=day&cursor="
    )
    assert ke.State("month", date(2026, 11, 1)).header() == "view=month&month=2026-11"
    today = date(2026, 12, 10)
    assert ke.parse_state("day", "2026-12-07", None, "cleaning", "day", "11:30", today) == s
    assert ke.parse_state("day", None, None, "none", "day", "", today) == ke.State("day", today)
    assert ke.parse_state("month", None, "2026-11", "none", "day", None, today) == ke.State(
        "month", date(2026, 11, 1)
    )
    assert ke.parse_state("month", None, None, "none", "day", None, today).day == date(2026, 12, 1)
    for bad in (("week", None), ("day", "2026-02-30")):
        with pytest.raises(ValueError):
            ke.parse_state(bad[0], bad[1], None, "none", "day", None, today)
    with pytest.raises(ValueError):
        ke.parse_state("day", None, None, "sometimes", "day", None, today)
    with pytest.raises(ValueError):
        ke.parse_state("day", None, None, "none", "day", "25:00", today)

    first = date(2026, 9, 12)
    assert ke.clamp(ke.State("day", date(2027, 1, 1)), first, today).day == today
    assert ke.clamp(ke.State("day", date(2026, 1, 1)), first, today).day == first
    assert ke.clamp(ke.State("month", date(2026, 8, 1)), first, today).day == date(2026, 9, 1)
    assert ke.clamp(ke.State("month", date(2027, 3, 1)), first, today).day == date(2026, 12, 1)
    assert ke.add_months(date(2026, 12, 1), 1) == date(2027, 1, 1)
    assert ke.add_months(date(2026, 1, 1), -1) == date(2025, 12, 1)


# --------------------------------------------------------------------------- taps: day view


DAY = ke.State("day", date(2026, 12, 7))


def test_day_taps_header_edges_and_buttons():
    assert ke.resolve_tap(DAY, 536, 70) == ke.HOME
    assert ke.resolve_tap(DAY, 60, 70).state.day == date(2026, 12, 6)  # the ‹ in the header
    assert ke.resolve_tap(DAY, 1010, 70).state.day == date(2026, 12, 8)  # the ›
    assert ke.resolve_tap(DAY, 40, 200).state.day == date(2026, 12, 6)  # left edge below the header
    assert ke.resolve_tap(DAY, 1060, 1250).state.day == date(2026, 12, 8)  # right edge, events area
    assert ke.resolve_tap(DAY, 40, 600).state.day == date(2026, 12, 6)  # the edge wins over the chart
    assert ke.resolve_tap(DAY, 536, 200) == ke.NOTHING  # middle of the summary
    assert ke.resolve_tap(DAY, 536, 1250) == ke.NOTHING

    # Compare cycles none -> yesterday -> cleaning -> best -> lastweek -> none, across its full width
    s, seen = DAY, []
    for _ in range(5):
        s = ke.resolve_tap(s, 60, 1050).state  # x=60 is inside the left edge zone: the button wins
        seen.append(s.compare)
    assert seen == ["yesterday", "cleaning", "best", "lastweek", "none"]
    assert ke.resolve_tap(DAY, 1015, 1050).state.zoom == "afternoon"  # under the right edge too
    assert ke.resolve_tap(DAY, 450, 1050).state.zoom == "morning"
    assert ke.resolve_tap(replace_zoom(DAY, "morning"), 650, 1050).state.zoom == "day"
    assert ke.resolve_tap(DAY, 340, 1050) == ke.NOTHING  # the gap between two buttons
    # zooming keeps a cursor inside the new window and drops one outside it
    with_cursor = ke.State("day", date(2026, 12, 7), cursor=690)
    assert ke.resolve_tap(with_cursor, 450, 1050).state.cursor == 690
    assert ke.resolve_tap(with_cursor, 900, 1050).state.cursor is None
    # stepping a day keeps compare, zoom and cursor
    moved = ke.resolve_tap(ke.State("day", date(2026, 12, 7), "best", "morning", 600), 40, 200).state
    assert (moved.day, moved.compare, moved.zoom, moved.cursor) == (date(2026, 12, 6), "best", "morning", 600)


def replace_zoom(s: ke.State, zoom: str) -> ke.State:
    from dataclasses import replace

    return replace(s, zoom=zoom)


def test_chart_taps_set_the_cursor_in_each_zoom_window():
    for zoom, (x0, x1) in ke.ZOOMS.items():
        s = replace_zoom(DAY, zoom)
        mid = (ke.CHART_LEFT + ke.CHART_RIGHT) / 2
        assert ke.resolve_tap(s, mid, 600).state.cursor == round((x0 + x1) / 2)
        assert ke.chart_minute(ke.chart_x(x0 + 75, zoom), zoom) == x0 + 75
    assert ke.ZOOMS["morning"] == (360, 720) and ke.ZOOMS["afternoon"] == (720, 1140)
    # 11:30 on the whole-day chart sits where the mockup has it (x ~ 494)
    assert ke.chart_x(690, "day") == pytest.approx(495, abs=2)
    assert ke.resolve_tap(DAY, 495, 500).state.cursor == 690
    assert ke.resolve_tap(DAY, 536, 980) == ke.NOTHING  # below the axis labels


# --------------------------------------------------------------------------- taps: month view


def test_month_grid_layout_5_and_6_rows():
    nov = date(2026, 11, 1)  # starts on a Sunday, 30 days: 6 rows
    dec = date(2026, 12, 1)  # starts on a Tuesday, 31 days: 5 rows
    assert ke.grid_rows(nov) == 6 and ke.grid_rows(dec) == 5
    assert ke.grid_rows(date(2027, 2, 1)) == 4  # a Monday-first February fits in 4
    cells = {d: (x, y) for d, x, y in ke.month_cells(nov)}
    assert cells[date(2026, 11, 1)] == (pytest.approx(ke.GRID_LEFT + 6 * ke.COL_PITCH), ke.GRID_TOP)
    assert cells[date(2026, 11, 2)] == (ke.GRID_LEFT, ke.GRID_TOP + ke.ROW_PITCH)
    assert cells[date(2026, 11, 30)] == (ke.GRID_LEFT, ke.GRID_TOP + 5 * ke.ROW_PITCH)
    # the mockup's cells: Monday column x 53-183, first row y 235-354
    assert cells[date(2026, 11, 9)][0] == 53 and ke.COL_PITCH - ke.GRID_GAP == pytest.approx(129, abs=1.5)


def test_month_taps_cells_edges_header():
    nov = ke.State("month", date(2026, 11, 1))
    today = date(2026, 12, 10)
    assert ke.resolve_tap(nov, 536, 70) == ke.HOME
    assert ke.resolve_tap(nov, 60, 70).state == ke.State("month", date(2026, 10, 1))
    assert ke.resolve_tap(nov, 1010, 70).state == ke.State("month", date(2026, 12, 1))
    # Monday 2 Nov is under the left edge: the cell wins
    assert ke.resolve_tap(nov, 100, 420, today=today).state == ke.State("day", date(2026, 11, 2))
    assert ke.resolve_tap(nov, 950, 290, today=today).state == ke.State("day", date(2026, 11, 1))
    # outside the grid the edges step months; the empty first-row cells do nothing
    assert ke.resolve_tap(nov, 40, 1250).state.day == date(2026, 10, 1)
    assert ke.resolve_tap(nov, 1060, 1250).state.day == date(2026, 12, 1)
    assert ke.resolve_tap(nov, 536, 290) == ke.NOTHING
    # days without a cell (before the first data, after today) are not tappable
    dec = ke.State("month", date(2026, 12, 1))
    cell = {d: (x, y) for d, x, y in ke.month_cells(dec.day)}
    x, y = cell[date(2026, 12, 20)]
    assert ke.resolve_tap(dec, x + 50, y + 50, today=today) == ke.NOTHING
    x, y = cell[date(2026, 12, 3)]
    assert ke.resolve_tap(dec, x + 50, y + 50, first=date(2026, 12, 5), today=today) == ke.NOTHING
    assert ke.resolve_tap(dec, x + 50, y + 50, today=today).state.day == date(2026, 12, 3)


def test_today_and_week_page_taps():
    today = date(2026, 12, 10)
    assert ke.resolve_page_tap("today", 536, 300, today).state == ke.State("day", today)
    assert ke.resolve_page_tap("today", 40, 400, today).state.day == today  # the whole block, edges too
    assert ke.resolve_page_tap("today", 536, 120, today) == ke.NOTHING  # header
    assert ke.resolve_page_tap("today", 536, 800, today) == ke.NOTHING  # the chart
    # Week: 30 bars from today-30 (left) to yesterday (right)
    assert ke.resolve_page_tap("week", 110, 500, today).state.day == today - timedelta(days=30)
    assert ke.resolve_page_tap("week", 1020, 500, today).state.day == today - timedelta(days=1)
    slot = (kindle_render.R - 104) / 30
    assert ke.resolve_page_tap("week", 104 + slot * 10.5, 620, today).state.day == today - timedelta(days=20)
    months = [date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)]
    assert ke.resolve_page_tap("week", 500, 1180, today, months).state == ke.State("month", date(2026, 9, 1))
    assert ke.resolve_page_tap("week", 500, 1180 + 46 * 3, today, months).state.day == date(2026, 12, 1)
    assert ke.resolve_page_tap("week", 500, 1180 + 46 * 3, today, months[:2]) == ke.NOTHING
    assert ke.resolve_page_tap("week", 500, 900, today, months) == ke.NOTHING  # this week vs last
    assert ke.resolve_page_tap("health", 500, 500, today) == ke.NOTHING


# --------------------------------------------------------------------------- maths


def test_sky_and_rain_labels():
    assert [ke.sky_label(v) for v in (0, 19.9, 20, 59, 60, 84, 85, 100)] == [
        "clear",
        "clear",
        "partly cloudy",
        "partly cloudy",
        "cloudy",
        "cloudy",
        "overcast",
        "overcast",
    ]
    assert ke.sky_label(None) is None
    assert [ke.rain_label(v) for v in (None, 0, 0.1, 1.0, 5, 20)] == [
        None,
        None,
        None,
        "light rain",
        "rain",
        "heavy rain",
    ]


def test_morning_afternoon_split_cursor_snap_and_readout_values():
    flat = [(float(m), 1000.0) for m in range(7 * 60, 17 * 60 + 1, 5)]  # 10 kWh, 5 before noon
    m, a = ke.split_kwh(None, flat)
    assert m == pytest.approx(5.0, abs=0.01) and a == pytest.approx(5.0, abs=0.01)
    m, a = ke.split_kwh(12.0, flat)  # scaled to the daily total
    assert (
        m == pytest.approx(6.0, abs=0.01) and a == pytest.approx(6.0, abs=0.01) and m + a == pytest.approx(12)
    )
    assert ke.split_kwh(8.0, []) == (None, None)
    assert ke.energy_until(12.0, flat, 9 * 60) == pytest.approx(2.4, abs=0.01)

    assert ke.snap_cursor(692, flat, "day") == 690
    assert ke.snap_cursor(1130, flat, "afternoon") == 1020  # last reading in the window
    assert ke.snap_cursor(500, flat, "afternoon") == 720
    assert ke.snap_cursor(None, flat, "day") is None
    assert ke.snap_cursor(600, [], "day") is None
    holed = [p for p in flat if not 600 < p[0] < 700]
    assert ke.power_at(flat, 692.5) == 1000.0
    assert ke.power_at(holed, 650) is None  # never across a gap
    assert ke.power_at([(600.0, 500.0), (605.0, 1500.0)], 602.5) == 1000.0
    assert ke.pct_change(1.91, 1.66) == pytest.approx(15.06, abs=0.01)
    assert (ke.signed(0.8), ke.signed(-1.25), ke.signed(0.01)) == ("+0.8", "−1.2", "±0.0")
    assert (ke.signed_pct(13.2), ke.signed_pct(-7.6), ke.signed_pct(0.2)) == ("+13%", "−8%", "±0%")


def test_readout_box_never_covers_the_marker():
    bounds = (116.0, 360.0, 1012.0, 894.0)
    w, h = 330.0, 140.0
    assert ke.readout_box(494, 479, w, h, bounds) == (518, 515)  # right-below, as in the mockup
    x, y = ke.readout_box(900, 479, w, h, bounds)  # near the right edge: left-below
    assert x + w < 900 and y > 479
    x, y = ke.readout_box(494, 850, w, h, bounds)  # near the bottom: right-above
    assert y + h < 850 and x > 494
    x, y = ke.readout_box(950, 850, w, h, bounds)  # bottom-right corner: left-above
    assert x + w < 950 and y + h < 850
    # morning zoom, cursor at the right: left-below would cover the rising curve; the empty top-left
    # corner wins
    rising = [(116 + i * 8.0, 890 - i * 4.0) for i in range(110)]
    x, y = ke.readout_box(940, 478, w, h, bounds, rising)
    assert (x, y) == (124, 360)
    assert not any(x <= px <= x + w and y <= py <= y + h for px, py in rising)


def test_effect_of_a_cleaning_or_change():
    on = date(2026, 12, 5)
    kwh = {on - timedelta(days=k): 12.0 for k in range(1, 6)}
    kwh.update({on + timedelta(days=k): 13.7 for k in range(1, 4)})
    clear = set(kwh)
    assert ke.effect_text(on, kwh, clear, date(2026, 12, 9)) == ("~+1.7 kWh/day since", pytest.approx(1.7))
    # only one clear day after so far: checking
    assert ke.effect_text(on, kwh, clear, on + timedelta(days=1))[0] == "checking…"
    # cloudy days after are left out
    assert (
        ke.effect_text(on, kwh, clear - {on + timedelta(days=2), on + timedelta(days=3)}, date(2026, 12, 9))[
            0
        ]
        == "checking…"
    )
    # at most 4 days each side, the latest before and the first after
    kwh2 = {on - timedelta(days=k): (20.0 if k > 4 else 10.0) for k in range(1, 9)}
    kwh2.update({on + timedelta(days=k): (30.0 if k > 4 else 11.0) for k in range(1, 9)})
    assert ke.effect_text(on, kwh2, set(kwh2), date(2026, 12, 20))[1] == pytest.approx(1.0)


def _poa(day: date, minute: float) -> float:
    """A clear-sky shape between 06:30 and 17:30 (enough for the detector's normalising)."""
    a, b = 390, 1050
    return 1000 * math.sin(math.pi * (minute - a) / (b - a)) if a < minute < b else 0.0


def _clear_curve(shadow: tuple[int, int] | None, factor: float = 0.4) -> list[tuple[float, float]]:
    out = []
    for m in range(390, 1051, 5):
        w = 2.0 * _poa(date(2026, 12, 1), m)
        if shadow and shadow[0] <= m < shadow[1]:
            w *= factor
        out.append((float(m), w))
    return out


def test_shadow_band_detected_only_when_consistent():
    days = [date(2026, 11, 20) + timedelta(days=i) for i in range(14)]
    # 07:00-09:00 shadowed on 11 of 14 days (79 %): one band over both hours
    curves = {d: _clear_curve((420, 540) if i % 5 else None) for i, d in enumerate(days)}
    assert ke.shadow_hours(curves, _poa) == [(420, 540)]
    # on 9 of 14 days (64 %): not consistent enough
    curves = {d: _clear_curve((420, 540) if i < 9 else None) for i, d in enumerate(days)}
    assert ke.shadow_hours(curves, _poa) == []
    # a mild dip (75 % of midday) is not a shadow
    curves = {d: _clear_curve((420, 540), factor=0.75) for d in days}
    assert ke.shadow_hours(curves, _poa) == []
    # too few clear days to say
    curves = {d: _clear_curve((420, 540)) for d in days[:4]}
    assert ke.shadow_hours(curves, _poa) == []
    # no shadow at all
    assert ke.shadow_hours({d: _clear_curve(None) for d in days}, _poa) == []


def test_clear_sky_irradiance_on_the_panels():
    # Pune at noon in December: the sun is in the south, ~50 degrees up
    noon = datetime(2026, 12, 7, 12, 30, tzinfo=IST)
    east, north, up = ke.sun_vector(18.5, 73.8, noon)
    assert north < 0 and 0.7 < up < 0.85
    flat = ke.clear_sky_poa(18.5, 73.8, 0, 0, noon)
    south = ke.clear_sky_poa(18.5, 73.8, 18, 0, noon)
    assert 700 < flat < south < 1100  # tilting towards the winter sun helps
    night = datetime(2026, 12, 7, 23, 0, tzinfo=IST)
    assert ke.clear_sky_poa(18.5, 73.8, 18, 45, night) == 0.0
    # a south-west panel gets more in the afternoon than at the same angle from noon in the morning
    am = ke.clear_sky_poa(18.5, 73.8, 18, 45, noon - timedelta(hours=3))
    pm = ke.clear_sky_poa(18.5, 73.8, 18, 45, noon + timedelta(hours=3))
    assert pm > am


def test_compare_day_choice_for_each_mode():
    day = date(2026, 12, 7)
    kwh = {date(2026, 12, k): v for k, v in ((1, 13.0), (2, 14.0), (3, 12.0), (4, 9.0), (6, 13.5), (7, 13.3))}
    wx = {date(2026, 12, 3): {"gti": 5200.0, "cloud": 5.0}, date(2026, 12, 2): {"gti": 4800.0, "cloud": 30.0}}
    assert ke.compare_day("yesterday", day, kwh, date(2026, 12, 10), wx, []) == (date(2026, 12, 6), None)
    assert ke.compare_day("lastweek", day, kwh, date(2026, 12, 10), wx, []) == (date(2026, 11, 30), None)
    assert ke.compare_day("best", day, kwh, date(2026, 12, 10), wx, []) == (date(2026, 12, 2), None)
    # the best day leaves out the day itself and today's partial value
    assert ke.compare_day("best", date(2026, 12, 2), kwh, date(2026, 12, 10), wx, [])[0] == date(2026, 12, 6)
    assert ke.compare_day("best", day, {day: 5.0}, date(2026, 12, 10), wx, []) == (
        None,
        "no other day in Dec yet",
    )
    # cleaning: the clearest of the 7 days before the latest cleaning on or before the day
    cleanings = [date(2026, 11, 1), date(2026, 12, 5)]
    assert ke.compare_day("cleaning", day, kwh, date(2026, 12, 10), wx, cleanings) == (
        date(2026, 12, 3),
        None,
    )
    assert ke.compare_day("cleaning", day, kwh, date(2026, 12, 10), wx, []) == (
        None,
        "no cleaning logged before 7 Dec",
    )
    # without weather, the best kWh of those days
    assert ke.compare_day("cleaning", day, kwh, date(2026, 12, 10), {}, cleanings)[0] == date(2026, 12, 2)


# --------------------------------------------------------------------------- collect + draw (database)


def _week_of_data(db, pid):
    """1-9 Dec with readings and weather; 5 Dec cleaned, 7 Dec a system change, a bill due 11 Dec."""
    from app.db.models import DataSource, Forecast, ModelVersion, UtilityBill

    for k in range(1, 10):
        d = date(2026, 12, k)
        if k == 4:
            continue  # a day without any data
        peak = 1800.0 if k < 5 else 2000.0
        _seed_day(db, pid, d, round(12.0 if k < 5 else 13.6, 1), peak_w=peak, gti=5000.0 - 10 * k)
    _seed_day(db, pid, date(2026, 12, 10), 6.2, peak_w=2000.0, gti=None)  # today so far
    _cleaning(db, pid, date(2026, 12, 5))
    _event(db, pid, date(2026, 12, 7), "Shadow MPPT on")
    db.add(
        UtilityBill(
            plant_id=pid,
            bill_month=date(2026, 11, 1),
            bill_date=date(2026, 11, 20),
            due_date=date(2026, 12, 11),
            reading_from=date(2026, 10, 14),
            reading_to=date(2026, 11, 14),
            import_kwh=120,
            export_kwh=200,
            current_bill=445.0,
            amount_payable=450.0,
        )
    )
    mv = ModelVersion(
        plant_id=pid,
        algorithm="random_forest",
        version_tag="t1",
        data_sources=[DataSource.SEMS_API.value],
        trained_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    db.add(mv)
    db.flush()
    issued = datetime(2026, 12, 6, 21, 0, tzinfo=IST)
    db.add(
        Forecast(
            plant_id=pid,
            model_version_id=mv.id,
            target_date=date(2026, 12, 7),
            issued_at=issued,
            predicted_kwh=11.8,
            weather_input_kind="forecast",
        )
    )
    # a later forecast issued during the day itself is not "the forecast was"
    db.add(
        Forecast(
            plant_id=pid,
            model_version_id=mv.id,
            target_date=date(2026, 12, 7),
            issued_at=issued + timedelta(hours=14),
            predicted_kwh=13.0,
            weather_input_kind="forecast",
        )
    )
    db.commit()


def test_day_view_numbers_compare_and_events(db, plant, texts):
    pid = plant["id"]
    _week_of_data(db, pid)
    p = _plant_row(db, pid)
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 7), "cleaning", "day", 692), NOW)
    assert d.kwh == 13.6 and not d.partial
    assert d.forecast_kwh == 11.8 and d.forecast_pct == pytest.approx(15.25, abs=0.01)
    assert d.peak == (pytest.approx(735.0), pytest.approx(2000.0))  # the middle of 07:00-17:30
    assert d.morning + d.afternoon == pytest.approx(13.6)
    assert d.after_cleaning == 2 and d.day_events == ["Shadow MPPT on"]
    # before cleaning: the clearest of 28 Nov - 4 Dec with data (gti falls by 10/day: 1 Dec)
    assert d.compare.day == date(2026, 12, 1) and d.compare.missing is None and d.compare.curve
    # the cursor snaps to the nearest reading and reads both days at that time
    assert d.state.cursor == 690 and d.cursor.minute == 690
    w = 2000 * math.sin(math.pi * (690 - 420) / 630)
    assert d.cursor.kw == pytest.approx(w / 1000)
    assert d.cursor.compare_kw == pytest.approx(w * 0.9 / 1000)
    assert d.cursor.compare_pct == pytest.approx(11.1, abs=0.1)
    assert d.cursor.kwh_so_far == pytest.approx(
        13.6 * ke.kr.curve_energy_kwh(d.curve, 690) / ke.kr.curve_energy_kwh(d.curve)
    )
    rows = [(r.day, r.text, r.note) for r in d.events]
    assert rows[0][:2] == (date(2026, 12, 5), "Panels cleaned") and rows[0][2].endswith("kWh/day since")
    assert rows[1][:2] == (date(2026, 12, 7), "Shadow MPPT on")
    assert rows[2] == (date(2026, 12, 11), "Bill due ₹450", "")

    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    joined = "\n".join(texts)
    assert "Mon 7 Dec" in texts
    assert "clear · 2 days after cleaning · Shadow MPPT on" in texts
    assert "Forecast was 11.8 kWh · +15%" in texts
    assert any(t.startswith("vs 1 Dec: +") for t in texts)
    assert "1 Dec (before cleaning)" in texts and "11:30  1.91 kW" not in joined  # synthetic numbers here
    assert any(t.startswith("11:30  ") and t.endswith(" kW") for t in texts)
    assert any(t.startswith("1 Dec: ") and "(+11%)" in t for t in texts)
    assert "Before cleaning ▸" in texts and "EVENTS THIS WEEK" in texts and "Bill due ₹450" in texts
    assert "Tap chart = read value · ‹ › = day · header = back to Today" in texts


def test_compare_with_a_missing_day_draws_no_line(db, plant, texts):
    pid = plant["id"]
    _week_of_data(db, pid)
    p = _plant_row(db, pid)
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 5), "yesterday", "day", 600), NOW)
    assert (
        d.compare.day == date(2026, 12, 4)
        and d.compare.missing == "no data for 4 Dec"
        and not d.compare.curve
    )
    assert d.cursor.compare_kw is None
    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    assert "no data for 4 Dec" in texts and "4 Dec (yesterday)" not in texts
    assert not any(t.startswith("4 Dec:") for t in texts)  # nothing about it in the readout

    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 3), "cleaning"), NOW)
    assert d.compare.missing == "no cleaning logged before 3 Dec"
    # the first data day: last week is before any data
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 1), "lastweek"), NOW)
    assert d.compare.missing == "no data for 24 Nov"


def test_day_view_today_zoom_and_no_data(db, plant, texts):
    pid = plant["id"]
    _week_of_data(db, pid)
    p = _plant_row(db, pid)
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 10), zoom="morning"), NOW)
    assert d.partial and d.kwh == 6.2 and d.forecast_kwh is None
    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    assert "kWh so far" in texts and "Thu 10 Dec" in texts
    assert [t for t in texts if t.endswith(":00")] == [f"{h:02d}:00" for h in range(6, 13)]
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 10), zoom="afternoon"), NOW)
    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    assert [t for t in texts if t.endswith(":00")] == [f"{h:02d}:00" for h in range(12, 20)]

    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 4)), NOW)
    assert d.kwh is None and d.curve == [] and d.cursor is None
    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    assert "No data" in texts and "No readings for this day" in texts and "No readings for 4 Dec" in texts


def test_forecast_from_a_demo_model_is_not_shown(db, plant, texts):
    from app.db.models import DataSource, Forecast, ModelVersion

    pid = plant["id"]
    _seed_day(db, pid, date(2026, 12, 8), 13.0)
    mv = ModelVersion(
        plant_id=pid,
        algorithm="rf",
        version_tag="demo",
        data_sources=[DataSource.SYNTHETIC.value],
        trained_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    db.add(mv)
    db.flush()
    db.add(
        Forecast(
            plant_id=pid,
            model_version_id=mv.id,
            target_date=date(2026, 12, 8),
            issued_at=datetime(2026, 12, 7, 21, tzinfo=IST),
            predicted_kwh=9.0,
            weather_input_kind="forecast",
        )
    )
    db.commit()
    d = ke.collect_day(db, _plant_row(db, pid), ke.State("day", date(2026, 12, 8)), NOW)
    assert d.forecast_kwh is None
    texts.clear()
    ke.draw_day(kindle_render.Canvas(1072, 1448), d)
    assert not any("Forecast" in t for t in texts)


def test_synthetic_days_are_not_explored(db, plant):
    from app.db.models import DataSource
    from app.services.energy_store import upsert_daily_energy

    pid = plant["id"]
    upsert_daily_energy(
        db,
        [
            {
                "plant_id": pid,
                "date": date(2026, 12, 2),
                "generation_kwh": 99.0,
                "source": DataSource.SYNTHETIC,
                "is_complete": True,
            }
        ],
    )
    db.commit()
    p = _plant_row(db, pid)
    assert ke.first_data_day(db, p) is None
    _seed_day(db, pid, date(2026, 12, 5), 13.0)
    d = ke.collect_day(db, p, ke.State("day", date(2026, 12, 2)), NOW)
    assert d.state.day == date(2026, 12, 5)  # clamped to the first real day
    m = ke.collect_month(db, p, ke.State("month", date(2026, 12, 1)), NOW)
    assert m.days == {date(2026, 12, 5): 13.0}


def test_month_view_numbers_grey_levels_and_notes(db, plant, texts):
    pid = plant["id"]
    values = (
        [15.4, 15.2, 15.1, 15.0, 14.9, 15.3, 15.2] + [13.0] * 16 + [11.0, 10.8, 10.9, 10.6, 10.4, 10.5, 10.4]
    )
    nov = [date(2026, 11, 1) + timedelta(days=i) for i in range(30)]
    for d, v in zip(nov, values, strict=True):
        if d == date(2026, 11, 12):
            continue  # missing
        _seed_day(db, pid, d, 4.8 if d == date(2026, 11, 2) else v, readings=False, gti=5000.0)
    p = _plant_row(db, pid)
    m = ke.collect_month(db, p, ke.State("month", date(2026, 11, 1)), NOW)
    assert m.missing == 1 and len(m.days) == 29
    assert m.best == (date(2026, 11, 1), 15.4) and m.lowest == (date(2026, 11, 2), 4.8)
    assert m.scale == (5.0, 3.0)  # swatches 5, 8, 11, 14 as in the mockup
    assert [ke.cell_grey(v, m.scale) for v in (4.8, 8.0, 10.1, 11.0, 12.2, 14.0, 15.4)] == [
        221,
        170,
        136,
        119,
        102,
        68,
        51,
    ]
    assert m.notes[0].startswith("2 Nov: 4.8 kWh")
    assert m.notes[1].startswith("First week ") and "(−" in m.notes[1]
    texts.clear()
    ke.draw_month(kindle_render.Canvas(1072, 1448), m)
    assert "November 2026" in texts and "Mo" in texts and "Su" in texts
    line = next(t for t in texts if "kWh ·" in t)
    assert (
        line.startswith(f"{round(sum(m.days.values()))} kWh · avg ")
        and "best 15.4 · lowest 4.8 · 1 day missing" in line
    )
    assert [t for t in texts if t in ("5", "8", "11", "14")][-4:] == ["5", "8", "11", "14"]
    assert (
        "lighter = less kWh" in texts
        and "Tap a day = open it · ‹ › = month · header = back to Today" in texts
    )
    assert "15.4" in texts and "12" in texts  # the missing day keeps its number, without a value

    # the current month: today is not in the figures, later days have no cell; a past day whose row
    # was never filled (0.0, partial) is missing, not a real low day; yesterday's row, still partial
    # until the next morning's sync, keeps its value
    _seed_day(db, pid, date(2026, 12, 8), 0.0, readings=False, complete=False)
    _seed_day(db, pid, date(2026, 12, 9), 13.2, readings=False, complete=False)
    _seed_day(db, pid, date(2026, 12, 10), 6.1, readings=False, complete=False)
    m = ke.collect_month(db, p, ke.State("month", date(2026, 12, 1)), NOW)
    assert m.days == {date(2026, 12, 9): 13.2} and m.today_kwh == 6.1 and m.missing == 8
    assert ke.collect_day(db, p, ke.State("day", date(2026, 12, 8)), NOW).kwh is None
    texts.clear()
    ke.draw_month(kindle_render.Canvas(1072, 1448), m)
    assert any(t.startswith("13 kWh so far") for t in texts) and "11" not in texts


def test_month_notes_name_a_cause_only_with_the_health_check(db, plant, monkeypatch):
    pid = plant["id"]
    for i in range(30):
        d = date(2026, 11, 1) + timedelta(days=i)
        _seed_day(db, pid, d, 15.0 - i * 0.15, readings=False, gti=5000.0)
    p = _plant_row(db, pid)
    for verdict, phrase in (
        ("degraded", "dust or shade likely"),
        ("normal", "in line with the season"),
        ("unknown", None),
    ):
        monkeypatch.setattr(ke, "_perf", lambda *a, v=verdict, **k: ke.kp.PerfCheck(v, [], [], []))
        notes = ke.collect_month(db, p, ke.State("month", date(2026, 11, 1)), NOW).notes
        trend = next(n for n in notes if n.startswith("First week"))
        if phrase:
            assert phrase in trend
        else:
            assert "dust" not in trend and "season" not in trend


# --------------------------------------------------------------------------- endpoint


def _explore(client, token, **params):
    headers = {"X-Device-Token": token} if token is not None else {}
    return client.get("/api/kindle/explore.png", headers=headers, params=params)


def _real_today() -> date:
    return datetime.now(IST).date()


def test_explore_endpoint_auth_state_header_and_404s(client, auth, plant, db):
    pid = plant["id"]
    assert _explore(client, None).status_code == 401
    assert _explore(client, "kd_wrong").status_code == 401
    dev = _device(client, auth, pid)
    token = dev["token"]
    today = _real_today()
    for k in range(1, 4):
        _seed_day(db, pid, today - timedelta(days=k), 12.0 + k)

    r = _explore(client, token, view="day", date=(today - timedelta(days=2)).isoformat())
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert (
        r.headers["X-Explore-State"]
        == f"view=day&date={today - timedelta(days=2)}&compare=none&zoom=day&cursor="
    )
    # out of range dates are clamped to [first data day, today]
    r = _explore(client, token, date="2020-01-01")
    assert r.headers["X-Explore-State"].startswith(f"view=day&date={today - timedelta(days=3)}&")
    r = _explore(client, token, date="2099-01-01")
    assert r.headers["X-Explore-State"].startswith(f"view=day&date={today}&")
    r = _explore(client, token, view="month", month="2099-01")
    assert r.headers["X-Explore-State"] == f"view=month&month={today:%Y-%m}"
    for bad in (
        {"compare": "often"},
        {"zoom": "night"},
        {"view": "year"},
        {"date": "2026-02-30"},
        {"cursor": "9:5"},
        {"tap": "1,2,3"},
        {"rotate": "45"},
        {"from": "week"},
    ):
        assert _explore(client, token, **bad).status_code == 422, bad

    # header tap = home; › on today = nothing changes; an empty spot = none
    r = _explore(client, token, date=today.isoformat(), tap="536,60")
    assert r.status_code == 204 and r.headers["X-Explore-State"] == "home"
    r = _explore(client, token, date=today.isoformat(), tap="1050,700")
    assert r.status_code == 204 and r.headers["X-Explore-State"] == "none"
    r = _explore(client, token, date=today.isoformat(), tap="536,1250")
    assert r.status_code == 204 and r.headers["X-Explore-State"] == "none"
    # ‹ goes back a day, keeping the mode; Compare cycles
    r = _explore(client, token, date=today.isoformat(), compare="best", tap="20,700")
    assert (
        r.headers["X-Explore-State"]
        == f"view=day&date={today - timedelta(days=1)}&compare=best&zoom=day&cursor="
    )
    r = _explore(client, token, date=today.isoformat(), compare="lastweek", tap="150,1050")
    assert r.headers["X-Explore-State"].endswith("&compare=none&zoom=day&cursor=")
    # a chart tap snaps to the nearest reading
    r = _explore(client, token, date=(today - timedelta(days=1)).isoformat(), tap="495,600")
    assert r.status_code == 200 and r.headers["X-Explore-State"].endswith("&cursor=11:30")

    # revoked token
    client.delete(f"/api/plants/{pid}/kindle/devices/{dev['id']}", headers=auth)
    assert _explore(client, token).status_code == 403


def test_explore_taps_are_scaled_from_image_pixels_and_cached(client, auth, plant, db):
    pid = plant["id"]
    token = _device(client, auth, pid)["token"]
    today = _real_today()
    for k in range(1, 3):
        _seed_day(db, pid, today - timedelta(days=k), 13.0)
    day = (today - timedelta(days=1)).isoformat()
    # a half-size image: the same chart point is at half the pixels
    r = _explore(client, token, date=day, tap="247,300", w=536, h=724)
    assert r.headers["X-Explore-State"].endswith("&cursor=11:30")
    r1 = _explore(client, token, date=day)
    assert r1.headers["X-Cache"] == "miss"
    r2 = _explore(client, token, date=day)
    assert r2.headers["X-Cache"] == "hit" and r2.content == r1.content
    # every part of the state is in the cache key
    for extra in (
        {"compare": "yesterday"},
        {"zoom": "morning"},
        {"cursor": "10:00"},
        {"rotate": 90},
        {"w": 536, "h": 724},
    ):
        assert _explore(client, token, date=day, **extra).headers["X-Cache"] == "miss", extra
    # landscape: the PNG comes back rotated
    r = _explore(client, token, date=day, rotate=90)
    from tests.test_kindle import _ihdr

    assert _ihdr(r.content)[:2] == (1448, 1072)


def test_explore_from_the_today_and_week_pages(client, auth, plant, db):
    pid = plant["id"]
    token = _device(client, auth, pid)["token"]
    today = _real_today()
    for k in range(1, 40):
        _seed_day(db, pid, today - timedelta(days=k), 12.0, readings=False, gti=None)
    r = _explore(client, token, **{"from": "today", "tap": "536,300"})
    assert r.status_code == 200 and r.headers["X-Explore-State"] == ke.State("day", today).header()
    r = _explore(client, token, **{"from": "today", "tap": "536,800"})
    assert r.status_code == 204 and r.headers["X-Explore-State"] == "none"
    r = _explore(client, token, **{"from": "week", "tap": "1020,500"})
    assert r.headers["X-Explore-State"] == ke.State("day", today - timedelta(days=1)).header()
    months = ke.week_months(db, _plant_row(db, pid))
    r = _explore(client, token, **{"from": "week", "tap": f"500,{int(kp_month_y(len(months) - 1))}"})
    assert r.headers["X-Explore-State"] == f"view=month&month={months[-1]:%Y-%m}"
    r = _explore(client, token, **{"from": "week", "tap": "536,900"})
    assert r.status_code == 204


def kp_month_y(i: int) -> float:
    return ke.kp.MONTH_ROW_Y0 + ke.kp.MONTH_ROW_STEP * i - 10


def test_explore_without_any_data(client, auth, plant, texts):
    token = _device(client, auth, plant["id"])["token"]
    r = _explore(client, token)
    assert r.status_code == 200 and "No data yet" in texts


# --------------------------------------------------------------------------- plant events API


def test_plant_events_api(client, auth, plant):
    from tests.test_sharing import _invite

    pid = plant["id"]
    url = f"/api/plants/{pid}/plant-events"
    assert client.get(url).status_code == 401
    assert client.post(url, json={"text": "x"}).status_code == 401

    r = client.post(url, headers=auth, json={"happened_on": "2026-12-07", "text": "  Shadow MPPT on "})
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["happened_on"] == "2026-12-07" and first["text"] == "Shadow MPPT on"
    r = client.post(url, headers=auth, json={"text": "Inverter firmware updated"})  # defaults to today
    assert r.status_code == 201 and r.json()["happened_on"] == _real_today().isoformat()
    # several on one day are fine; empty text, long text and future dates are not
    assert (
        client.post(
            url, headers=auth, json={"happened_on": "2026-12-07", "text": "Wiring checked"}
        ).status_code
        == 201
    )
    assert client.post(url, headers=auth, json={"text": "   "}).status_code == 422
    assert client.post(url, headers=auth, json={"text": "x" * 121}).status_code == 422
    future = (_real_today() + timedelta(days=1)).isoformat()
    assert client.post(url, headers=auth, json={"happened_on": future, "text": "x"}).status_code == 422

    items = client.get(url, headers=auth).json()["items"]
    assert [i["text"] for i in items][-2:] == ["Wiring checked", "Shadow MPPT on"]  # newest first

    inv = _invite(client, auth, pid)
    tok = client.post(f"/api/invitations/{inv['token']}/accept", json={"password": "family-pass-1"}).json()
    viewer = {"Authorization": f"Bearer {tok['access_token']}"}
    assert client.get(url, headers=viewer).status_code == 200
    assert client.post(url, headers=viewer, json={"text": "x"}).status_code == 403
    assert client.delete(f"{url}/{first['id']}", headers=viewer).status_code == 403

    assert client.delete(f"{url}/{first['id']}", headers=auth).status_code == 204
    assert client.delete(f"{url}/{first['id']}", headers=auth).status_code == 404
    assert "Shadow MPPT on" not in [i["text"] for i in client.get(url, headers=auth).json()["items"]]
