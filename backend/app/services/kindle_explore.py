"""Kindle Explore mode: a day view and a month calendar, reached by tapping (``/kindle/explore.png``).

The server owns all layout knowledge. The Kindle sends the current state (the ``X-Explore-State``
string it got last time) plus the tapped pixel; ``resolve_tap`` works out what was hit (chart,
buttons, ‹ › edges, a calendar cell, the header) and the endpoint renders the resulting state and
returns it in ``X-Explore-State`` again. The Kindle script never needs to know where anything is.

Numbers come from the same places as the rest of the dashboard: real (non-synthetic) daily rows
and readings via ``analytics``, forecasts hidden when their model was trained on demo data, the
panel-cleaning and plant-event logs, the latest bill and the Health performance check. Causes
(dust, shadow) are only named when that check supports them; otherwise the notes are numbers.
"""

from __future__ import annotations

import calendar
import math
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.db.models import (
    DailyEnergy,
    DataSource,
    EnergyReading,
    Forecast,
    ModelVersion,
    PanelCleaning,
    Plant,
    PlantEvent,
    UtilityBill,
    WeatherDaily,
    WeatherKind,
)
from app.services import analytics
from app.services import kindle_pages as kp
from app.services import kindle_render as kr
from app.services.energy_store import one_reading_per_slot

M, R, BASE_W, BASE_H = kr.M, kr.R, kr.BASE_W, kr.BASE_H
BLACK, DARK, MID, LIGHT, FAINT, WHITE = kr.BLACK, kr.DARK, kr.MID, kr.LIGHT, kr.FAINT, kr.WHITE
SHADE = 238  # the shadow band: lighter than any other grey on the page (14 x 17)

VIEWS = ("day", "month")
COMPARES = ("none", "yesterday", "cleaning", "best", "lastweek")  # the Compare button cycles these
COMPARE_NAMES = {
    "none": "none",
    "yesterday": "yesterday",
    "cleaning": "before cleaning",
    "best": "best day",
    "lastweek": "last week",
}
# Chart windows (local minutes of day). The whole day is fixed so a tap maps to a time without data.
ZOOMS = {"day": (360, 1140), "morning": (360, 720), "afternoon": (720, 1140)}
NOON = 720

# ---- layout (design units, 1072 x 1448). Tap zones below are derived from these.
HEADER_H = 150.0
EDGE = 0.15  # ‹ › tap zones: left / right 15 % of the width
CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM = 112.0, 1016.0, 350.0, 900.0
CHART_TAP_TOP, CHART_TAP_BOTTOM = 318.0, 962.0  # the plot plus the axis labels
BUTTONS_TOP, BUTTONS_BOTTOM = 1016.0, 1094.0
BUTTONS = (
    ("compare", 48.0, 330.0),
    ("morning", 350.0, 560.0),
    ("day", 576.0, 770.0),
    ("afternoon", 786.0, 1024.0),
)
GRID_LEFT, GRID_RIGHT, GRID_TOP = 53.0, 1019.0, 235.0
GRID_GAP, CELL_H, ROW_PITCH = 9.0, 119.0, 128.0
COL_PITCH = (GRID_RIGHT - GRID_LEFT + GRID_GAP) / 7

# ---- rules
SKY_CLEAR, SKY_PARTLY, SKY_CLOUDY = (
    20,
    60,
    85,
)  # daytime mean cloud cover %: clear / partly / cloudy / overcast
CLEANING_RECENT_DAYS = 14  # "N days after cleaning" in the header line
EFFECT_DAYS, EFFECT_MIN_DAYS, EFFECT_WINDOW = 4, 2, 14  # cleaning/event effect: up to 4 clear days each side
SHADOW_CLEAR_DAYS, SHADOW_MIN_DAYS = 14, 5  # shadow band: the last 14 clear-ish days, at least 5
SHADOW_LOW, SHADOW_SHARE = 0.6, 0.7  # an hour is shadowed: < 60 % of midday on >= 70 % of those days
SHADOW_MIN_POA = 50.0  # W/m2: hours with less clear-sky sun on the panels are not judged
CACHE_TTL_S = 600


# --------------------------------------------------------------------------- state


@dataclass(frozen=True)
class State:
    view: str = "day"
    day: date = date(2000, 1, 1)  # the day shown, or the first of the month shown
    compare: str = "none"
    zoom: str = "day"
    cursor: int | None = None  # local minute of day

    def header(self) -> str:
        """The ``X-Explore-State`` value; the Kindle sends it back as query parameters."""
        if self.view == "month":
            return f"view=month&month={self.day:%Y-%m}"
        cur = f"{self.cursor // 60:02d}:{self.cursor % 60:02d}" if self.cursor is not None else ""
        return f"view=day&date={self.day.isoformat()}&compare={self.compare}&zoom={self.zoom}&cursor={cur}"

    def is_default_day(self) -> bool:
        return self.view == "day" and self.compare == "none" and self.zoom == "day" and self.cursor is None


def parse_hhmm(s: str | None) -> int | None:
    if not s:
        return None
    try:
        h, m = (int(x) for x in s.split(":"))
    except ValueError as exc:
        raise ValueError(f"bad time {s!r}") from exc
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"bad time {s!r}")
    return h * 60 + m


def parse_state(
    view: str, day: str | None, month: str | None, compare: str, zoom: str, cursor: str | None, today: date
) -> State:
    if view not in VIEWS:
        raise ValueError(f"unknown view {view!r}")
    if compare not in COMPARES:
        raise ValueError(f"unknown compare {compare!r}")
    if zoom not in ZOOMS:
        raise ValueError(f"unknown zoom {zoom!r}")
    if view == "month":
        if month:
            first = date.fromisoformat(month + "-01")
        elif day:
            first = date.fromisoformat(day).replace(day=1)
        else:
            first = today.replace(day=1)
        return State("month", first)
    d = date.fromisoformat(day) if day else today
    return State("day", d, compare, zoom, parse_hhmm(cursor))


def clamp(state: State, first: date, today: date) -> State:
    """Dates outside [first real data day, today] are pulled back to the nearest end."""
    if state.view == "month":
        lo, hi = first.replace(day=1), today.replace(day=1)
    else:
        lo, hi = first, today
    return replace(state, day=min(max(state.day, lo), hi))


def add_months(first: date, n: int) -> date:
    k = first.year * 12 + first.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


# --------------------------------------------------------------------------- taps


@dataclass(frozen=True)
class Action:
    kind: str  # "state" (render it) | "home" (back to Today) | "none" (nothing was hit)
    state: State | None = None


NOTHING = Action("none")
HOME = Action("home")


def chart_x(minute: float, zoom: str) -> float:
    x0, x1 = ZOOMS[zoom]
    return CHART_LEFT + (minute - x0) / (x1 - x0) * (CHART_RIGHT - CHART_LEFT)


def chart_minute(x: float, zoom: str) -> int:
    x0, x1 = ZOOMS[zoom]
    f = min(max((x - CHART_LEFT) / (CHART_RIGHT - CHART_LEFT), 0.0), 1.0)
    return round(x0 + f * (x1 - x0))


def month_cells(first: date) -> list[tuple[date, float, float]]:
    """(day, x0, y0) of every day of the month in a Monday-first grid (5 or 6 rows as needed)."""
    out = []
    lead = first.weekday()
    for i in range(calendar.monthrange(first.year, first.month)[1]):
        slot = lead + i
        out.append(
            (
                first + timedelta(days=i),
                GRID_LEFT + COL_PITCH * (slot % 7),
                GRID_TOP + ROW_PITCH * (slot // 7),
            )
        )
    return out


def grid_rows(first: date) -> int:
    return (first.weekday() + calendar.monthrange(first.year, first.month)[1] + 6) // 7


def _edge(x: float) -> int:
    if x < BASE_W * EDGE:
        return -1
    if x >= BASE_W * (1 - EDGE):
        return 1
    return 0


def resolve_tap(
    state: State, x: float, y: float, first: date | None = None, today: date | None = None
) -> Action:
    """What a tap at (x, y) (design units) on the Explore screen for ``state`` does.

    Header: the ‹ › corners step back / forward, the rest goes back to Today. Day view: the button
    row first (so Compare and Afternoon work across their whole width), then the ‹ › edges, then the
    chart (cursor). Month view: the calendar cells first (Monday and Sunday sit under the edges;
    days before ``first`` or after ``today`` have no cell), then the ‹ › edges. Dates are clamped
    by the caller.
    """
    edge = _edge(x)
    if y < HEADER_H:
        if edge == 0:
            return HOME
        return _step(state, edge)
    if state.view == "month":
        for d, x0, y0 in month_cells(state.day):
            if x0 <= x < x0 + COL_PITCH - GRID_GAP / 2 and y0 <= y < y0 + CELL_H + GRID_GAP / 2:
                if (first is not None and d < first) or (today is not None and d > today):
                    return NOTHING
                return Action("state", State("day", d))
        return _step(state, edge) if edge else NOTHING
    if BUTTONS_TOP <= y < BUTTONS_BOTTOM:
        for name, x0, x1 in BUTTONS:
            if x0 <= x < x1:
                if name == "compare":
                    nxt = COMPARES[(COMPARES.index(state.compare) + 1) % len(COMPARES)]
                    return Action("state", replace(state, compare=nxt))
                cursor = state.cursor
                if cursor is not None and not ZOOMS[name][0] <= cursor <= ZOOMS[name][1]:
                    cursor = None
                return Action("state", replace(state, zoom=name, cursor=cursor))
        return NOTHING
    if edge:
        return _step(state, edge)
    if CHART_TAP_TOP <= y < CHART_TAP_BOTTOM and CHART_LEFT - 30 <= x <= CHART_RIGHT + 30:
        return Action("state", replace(state, cursor=chart_minute(x, state.zoom)))
    return NOTHING


def _step(state: State, n: int) -> Action:
    if state.view == "month":
        return Action("state", replace(state, day=add_months(state.day, n)))
    return Action("state", replace(state, day=state.day + timedelta(days=n)))


def resolve_page_tap(page: str, x: float, y: float, today: date, months: list[date] | None = None) -> Action:
    """A tap on the Today or Week page (design units) that opens Explore, or NOTHING.

    Today: the TODAY SO FAR block opens today's day view. Week: a bar of the 30-day chart opens that
    day (the chart covers the full width, so here it wins over the page-flip edges); a BY MONTH row
    opens that month's calendar (``months`` = the rows shown, oldest first).
    """
    if page == "today":
        if kr.TODAY_BLOCK_TOP <= y < kr.TODAY_BLOCK_BOTTOM:
            return Action("state", State("day", today))
        return NOTHING
    if page != "week":
        return NOTHING
    if kp.WEEK_CHART_TOP - 20 <= y < kp.WEEK_CHART_BOTTOM + 56 and kp.WEEK_CHART_LEFT - 20 <= x <= R + 20:
        slot = (R - kp.WEEK_CHART_LEFT) / kp.WINDOW_DAYS
        i = min(max(int((x - kp.WEEK_CHART_LEFT) // slot), 0), kp.WINDOW_DAYS - 1)
        return Action("state", State("day", today - timedelta(days=kp.WINDOW_DAYS - i)))
    top = kp.MONTH_ROW_Y0 - 36
    if months and top <= y < top + kp.MONTH_ROW_STEP * len(months):
        i = int((y - top) // kp.MONTH_ROW_STEP)
        return Action("state", State("month", months[i]))
    return NOTHING


# --------------------------------------------------------------------------- maths


def sky_label(cloud_pct: float | None) -> str | None:
    if cloud_pct is None:
        return None
    if cloud_pct < SKY_CLEAR:
        return "clear"
    if cloud_pct < SKY_PARTLY:
        return "partly cloudy"
    if cloud_pct < SKY_CLOUDY:
        return "cloudy"
    return "overcast"


def rain_label(mm: float | None) -> str | None:
    if mm is None or mm < 0.2:
        return None
    if mm < 2.5:
        return "light rain"
    if mm < 10:
        return "rain"
    return "heavy rain"


def split_kwh(total: float | None, curve: list[tuple[float, float]]) -> tuple[float | None, float | None]:
    """Morning (before 12:00) and afternoon kWh: the day's total split by its power curve's shares
    (the curve alone when there is no daily row). (None, None) without a curve."""
    energy = kr.curve_energy_kwh(curve) if len(curve) >= 2 else 0.0
    if energy <= 0:
        return None, None
    morning = kr.curve_energy_kwh(curve, NOON)
    scale = total / energy if total is not None else 1.0
    return morning * scale, (energy - morning) * scale


def energy_until(total: float | None, curve: list[tuple[float, float]], minute: float) -> float | None:
    energy = kr.curve_energy_kwh(curve) if len(curve) >= 2 else 0.0
    if energy <= 0:
        return None
    upto = kr.curve_energy_kwh(curve, minute)
    return upto * (total / energy) if total is not None else upto


def power_at(curve: list[tuple[float, float]], minute: float) -> float | None:
    """W at ``minute``, interpolated between readings, never across a gap (> GAP_MIN)."""
    for (m0, w0), (m1, w1) in zip(curve, curve[1:], strict=False):
        if m0 <= minute <= m1:
            if m1 - m0 > kr.GAP_MIN:
                return None
            return w0 if m1 == m0 else w0 + (w1 - w0) * (minute - m0) / (m1 - m0)
    for m, w in curve:  # a lone reading close enough
        if abs(m - minute) <= kr.GAP_MIN / 3:
            return w
    return None


def snap_cursor(minute: int | None, curve: list[tuple[float, float]], zoom: str) -> int | None:
    """The reading time nearest to ``minute`` inside the chart window (None without readings)."""
    if minute is None:
        return None
    x0, x1 = ZOOMS[zoom]
    times = [m for m, _ in curve if x0 <= m <= x1]
    if not times:
        return None
    return round(min(times, key=lambda m: (abs(m - minute), m)))


def pct_change(a: float, b: float) -> float | None:
    return (a / b - 1) * 100 if b > 0 else None


def signed(v: float, digits: int = 1) -> str:
    r = round(v, digits)
    if r == 0:
        return f"±{abs(r):.{digits}f}"
    return f"{'+' if r > 0 else '−'}{abs(r):.{digits}f}"


def signed_pct(v: float) -> str:
    r = round(v)
    return f"{'+' if r > 0 else '−' if r < 0 else '±'}{abs(r)}%"


def effect_text(
    on: date, kwh: dict[date, float], clear: set[date], last_complete: date
) -> tuple[str, float | None]:
    """The measured effect of a change on ``on``: mean kWh of up to 4 clear-ish days after it
    against up to 4 before (within 14 days, the day itself left out). "checking…" with fewer than
    2 days on either side."""
    before = sorted(d for d in clear if on - timedelta(days=EFFECT_WINDOW) <= d < on and d in kwh)[
        -EFFECT_DAYS:
    ]
    after = sorted(
        d for d in clear if on < d <= min(on + timedelta(days=EFFECT_WINDOW), last_complete) and d in kwh
    )[:EFFECT_DAYS]
    if len(before) < EFFECT_MIN_DAYS or len(after) < EFFECT_MIN_DAYS:
        return "checking…", None
    diff = sum(kwh[d] for d in after) / len(after) - sum(kwh[d] for d in before) / len(before)
    return f"~{signed(diff)} kWh/day since", diff


# --------------------------------------------------------------------------- clear-sky sun on the panels


def sun_vector(lat: float, lon: float, when: datetime) -> tuple[float, float, float]:
    """(east, north, up) unit vector towards the sun (NOAA general solar position formulas)."""
    t = when.astimezone(UTC)
    hour = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * math.pi / 365 * (t.timetuple().tm_yday - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )
    tst = hour * 60 + eqtime + 4 * lon
    ha = math.radians(tst / 4 - 180)
    phi = math.radians(lat)
    east = -math.cos(decl) * math.sin(ha)
    north = math.cos(phi) * math.sin(decl) - math.sin(phi) * math.cos(decl) * math.cos(ha)
    up = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)
    return east, north, up


def clear_sky_poa(lat: float, lon: float, tilt: float, azimuth: float, when: datetime) -> float:
    """A rough clear-sky irradiance on the panels (W/m2): Meinel beam + 10 % diffuse + ground.

    ``azimuth`` uses the Open-Meteo convention (0 = south, -90 = east, 90 = west). Only used to
    normalise power hour by hour, so the absolute level does not matter, the shape does.
    """
    east, north, up = sun_vector(lat, lon, when)
    if up <= 0.02:
        return 0.0
    zen = math.degrees(math.acos(min(1.0, up)))
    am = 1 / (up + 0.50572 * (96.07995 - zen) ** -1.6364)
    dni = 1353 * 0.7 ** (am**0.678)
    dhi = 0.1 * dni
    b, a = math.radians(tilt), math.radians(azimuth)
    cos_inc = east * (-math.sin(a) * math.sin(b)) + north * (-math.cos(a) * math.sin(b)) + up * math.cos(b)
    ghi = dni * up + dhi
    return dni * max(cos_inc, 0.0) + dhi * (1 + math.cos(b)) / 2 + 0.2 * ghi * (1 - math.cos(b)) / 2


def shadow_hours(
    curves: dict[date, list[tuple[float, float]]],
    poa: Any,
    hours: range = range(6, 19),
) -> list[tuple[int, int]]:
    """Hours where clear-day output is consistently low: per day and hour, power / clear-sky
    irradiance on the panels ("normalised power"); an hour is low on a day when it is under 60 %
    of that day's midday level (11:00-14:00); it is shadowed when low on at least 70 % of the days
    that could judge it (at least 5). ``poa(day, minute)`` gives the clear-sky irradiance.
    Returns (start, end) minute ranges of the flagged hours merged; [] when not detected confidently.
    """
    if len(curves) < SHADOW_MIN_DAYS:
        return []
    low: dict[int, int] = {}
    judged: dict[int, int] = {}
    for day, curve in curves.items():
        norm: dict[int, float] = {}
        for h in hours:
            ws = [w for m, w in curve if h * 60 <= m < h * 60 + 60]
            if len(ws) < 3:
                continue
            sun = sum(poa(day, h * 60 + k) for k in (7.5, 22.5, 37.5, 52.5)) / 4
            if sun >= SHADOW_MIN_POA:
                norm[h] = sum(ws) / len(ws) / sun
        mid = [norm[h] for h in (11, 12, 13) if h in norm]
        if not mid:
            continue
        level = sum(mid) / len(mid)
        if level <= 0:
            continue
        for h, v in norm.items():
            if h in (11, 12, 13):
                continue
            judged[h] = judged.get(h, 0) + 1
            if v < SHADOW_LOW * level:
                low[h] = low.get(h, 0) + 1
    flagged = sorted(
        h for h, n in judged.items() if n >= SHADOW_MIN_DAYS and low.get(h, 0) / n >= SHADOW_SHARE
    )
    bands: list[tuple[int, int]] = []
    for h in flagged:
        if bands and bands[-1][1] == h * 60:
            bands[-1] = (bands[-1][0], h * 60 + 60)
        else:
            bands.append((h * 60, h * 60 + 60))
    return bands


# --------------------------------------------------------------------------- data


@dataclass
class CompareData:
    mode: str
    day: date | None = None
    curve: list[tuple[float, float]] = field(default_factory=list)
    kwh: float | None = None
    morning: float | None = None
    afternoon: float | None = None
    missing: str | None = None  # why there is no line ("no data for 3 Dec")

    @property
    def label(self) -> str:
        assert self.day is not None
        tag = f"best in {self.day:%b}" if self.mode == "best" else COMPARE_NAMES[self.mode]
        return f"{_dm(self.day)} ({tag})"


@dataclass
class Cursor:
    minute: int
    kw: float
    kwh_so_far: float | None
    compare_kw: float | None = None
    compare_pct: float | None = None


@dataclass
class EventRow:
    day: date
    text: str
    note: str = ""


@dataclass
class DayData:
    state: State
    today: date
    first: date
    kwh: float | None = None
    partial: bool = False
    curve: list[tuple[float, float]] = field(default_factory=list)
    peak: tuple[float, float] | None = None
    morning: float | None = None
    afternoon: float | None = None
    forecast_kwh: float | None = None
    forecast_pct: float | None = None
    sky: str | None = None
    cloud_pct: float | None = None
    rain: str | None = None
    after_cleaning: int | None = None
    day_events: list[str] = field(default_factory=list)
    compare: CompareData | None = None
    shadow: list[tuple[int, int]] = field(default_factory=list)
    cursor: Cursor | None = None
    events: list[EventRow] = field(default_factory=list)


@dataclass
class MonthData:
    state: State
    today: date
    first: date
    days: dict[date, float] = field(default_factory=dict)  # complete days with data
    today_kwh: float | None = None  # today's partial value when the month is the current one
    scale: tuple[float, float] = (5.0, 3.0)  # (lowest legend value, step): 4 swatches
    total: float | None = None
    avg: float | None = None
    best: tuple[date, float] | None = None
    lowest: tuple[date, float] | None = None
    missing: int = 0
    notes: list[str] = field(default_factory=list)


def _dm(d: date) -> str:
    return f"{d.day} {d:%b}"


def first_data_day(db: Session, plant: Plant) -> date | None:
    return db.scalar(
        select(func.min(DailyEnergy.date)).where(
            DailyEnergy.plant_id == plant.id, DailyEnergy.source != DataSource.SYNTHETIC
        )
    )


def plant_today(plant: Plant, now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(ZoneInfo(plant.timezone or "UTC")).date()


def _daily(
    db: Session, plant: Plant, start: date, end: date, today: date
) -> tuple[dict[date, float], dict[date, bool]]:
    """kWh per day. A past day whose row is still partial with nothing recorded (~0 kWh: the sync
    never filled it) counts as missing, not as a real low day. Yesterday is normally still marked
    partial until the next morning's sync, so a partial row with a real value is kept."""
    df = analytics.daily_frame(db, plant, start, end)
    if df.empty:
        return {}, {}
    complete = {d: bool(c) for d, c in zip(df["date"], df["is_complete"], strict=False)}
    kwh = {
        d: float(v)
        for d, v in zip(df["date"], df["generation_kwh"], strict=False)
        if v is not None and (d >= today or complete.get(d, True) or float(v) > 0.05)
    }
    return kwh, complete


def _weather(db: Session, plant: Plant, start: date, end: date) -> dict[date, dict[str, float | None]]:
    """Observed daily weather (tilted irradiance, cloud, rain) per day, NaNs as None."""
    w = analytics.weather_daily_frame(db, plant, start, end)
    out: dict[date, dict[str, float | None]] = {}

    def num(v: Any) -> float | None:
        return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)

    for d, gti, cloud, rain in zip(w["date"], w["gti_wh"], w["cloud_cover"], w["precip"], strict=False):
        out[d] = {"gti": num(gti), "cloud": num(cloud), "rain": num(rain)}
    return out


def _rain_mm(db: Session, plant: Plant, day: date, wx: dict[date, dict[str, float | None]]) -> float | None:
    """Observed rain, else the latest forecast for the day (recent days lag in the archive)."""
    obs = (wx.get(day) or {}).get("rain")
    if obs is not None:
        return obs
    return db.scalar(
        select(WeatherDaily.precipitation_sum)
        .where(
            WeatherDaily.plant_id == plant.id,
            WeatherDaily.kind == WeatherKind.FORECAST,
            WeatherDaily.date == day,
        )
        .order_by(desc(WeatherDaily.issued_at))
        .limit(1)
    )


def clear_set(days: list[date], kwh: dict[date, float], wx: dict[date, dict[str, float | None]]) -> set[date]:
    """Clear-ish days (Health's rule on tilted irradiance). Without any irradiance stored, every
    day with data counts, so effects can still be measured (less precisely)."""
    rows = [(d, kwh.get(d), (wx.get(d) or {}).get("gti")) for d in days]
    if not any(g for _, _, g in rows):
        return {d for d in days if d in kwh}
    return kp.clear_days(rows)


def _readings_by_day(db: Session, plant: Plant, start: date, end: date, tz: ZoneInfo) -> dict[date, list]:
    """Real readings of several days in one query: {local day: [(minute, W)]}."""
    t0 = datetime.combine(start, datetime.min.time(), tzinfo=tz).astimezone(UTC)
    t1 = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(UTC)
    rows = one_reading_per_slot(
        db.execute(
            select(EnergyReading.ts, EnergyReading.power_w, EnergyReading.source, EnergyReading.inverter_id)
            .where(
                EnergyReading.plant_id == plant.id,
                EnergyReading.ts >= t0,
                EnergyReading.ts < t1,
                EnergyReading.source != DataSource.SYNTHETIC,
            )
            .order_by(EnergyReading.ts)
        ).all()
    )
    out: dict[date, list[tuple[float, float]]] = {}
    for r in rows:
        if r.power_w is None:
            continue
        t = r.ts.astimezone(tz)
        out.setdefault(t.date(), []).append((t.hour * 60 + t.minute + t.second / 60, float(r.power_w)))
    return out


def _forecast_before(db: Session, plant: Plant, day: date, tz: ZoneInfo) -> float | None:
    """The latest forecast for ``day`` issued before the day began; None when there is none or its
    model was trained on demo data (never shown as real)."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=tz).astimezone(UTC)
    row = db.execute(
        select(Forecast.predicted_kwh, ModelVersion.data_sources)
        .outerjoin(ModelVersion, ModelVersion.id == Forecast.model_version_id)
        .where(Forecast.plant_id == plant.id, Forecast.target_date == day, Forecast.issued_at < start)
        .order_by(desc(Forecast.issued_at))
        .limit(1)
    ).first()
    if row is None:
        return None
    kwh, sources = row
    if sources and DataSource.SYNTHETIC.value in sources:
        return None
    return float(kwh)


def _daytime_cloud(db: Session, plant: Plant, day: date, tz: ZoneInfo, observed: list[dict]) -> float | None:
    rise, sett = kr._sun(plant, day, tz)
    sky = kr._sky(db, plant, day, tz, observed, range(rise.hour, sett.hour + 1))
    return sum(c for _, c in sky) / len(sky) if sky else None


def compare_day(
    mode: str,
    day: date,
    kwh: dict[date, float],
    complete_before: date,
    wx: dict[date, dict[str, float | None]],
    cleanings: list[date],
) -> tuple[date | None, str | None]:
    """The day to compare with, or (None, why not).

    yesterday / lastweek: 1 / 7 days earlier. best: the highest-kWh other day of the same month
    (complete days only). cleaning: the clearest day of the 7 days before the latest cleaning on or
    before ``day`` (most tilted irradiance, else least cloud, else most kWh).
    """
    if mode == "yesterday":
        return day - timedelta(days=1), None
    if mode == "lastweek":
        return day - timedelta(days=7), None
    if mode == "best":
        same = {d: v for d, v in kwh.items() if (d.year, d.month) == (day.year, day.month) and d != day}
        same = {d: v for d, v in same.items() if d < complete_before}
        if not same:
            return None, f"no other day in {day:%b} yet"
        return max(same, key=lambda d: (same[d], d)), None
    if mode == "cleaning":
        before = [c for c in cleanings if c <= day]
        if not before:
            return None, f"no cleaning logged before {_dm(day)}"
        c = max(before)
        cands = [c - timedelta(days=k) for k in range(1, 8) if c - timedelta(days=k) in kwh]
        if not cands:
            return c - timedelta(days=1), None  # shown as "no data for ..."

        def clearness(d: date) -> tuple[float, float, float]:
            w = wx.get(d) or {}
            gti = w.get("gti")
            cloud = w.get("cloud")
            return (gti if gti is not None else -1.0, -(cloud if cloud is not None else 101.0), kwh[d])

        return max(cands, key=clearness), None
    return None, None


def collect_day(db: Session, plant: Plant, state: State, now: datetime | None = None) -> DayData:
    tz = ZoneInfo(plant.timezone or "UTC")
    today = plant_today(plant, now)
    first = first_data_day(db, plant) or today
    state = clamp(state, first, today)
    day = state.day
    data = DayData(state=state, today=today, first=first)

    # one daily read and one weather read cover the shadow window, the compare candidates and the
    # effects of the week's events (14 days either side)
    monday = day - timedelta(days=day.weekday())
    start = min(day - timedelta(days=45), day - timedelta(days=7 + EFFECT_WINDOW + 1))
    end = min(max(day, monday + timedelta(days=6 + EFFECT_WINDOW)), today)
    kwh, complete = _daily(db, plant, start, end, today)
    wx = _weather(db, plant, start, end)

    intraday = analytics.intraday(db, plant, day)
    data.curve = kr._curve(intraday, tz)
    data.kwh = kwh.get(day)
    if data.kwh is None and len(data.curve) >= 2:
        data.kwh = kr.curve_energy_kwh(data.curve)  # readings without a daily row yet
    data.partial = day == today
    if data.curve:
        data.peak = max(data.curve, key=lambda p: p[1])
    data.morning, data.afternoon = split_kwh(kwh.get(day), data.curve)

    fc = _forecast_before(db, plant, day, tz)
    if fc is not None:
        data.forecast_kwh = fc
        if data.kwh is not None and not data.partial:
            data.forecast_pct = pct_change(data.kwh, fc)

    data.cloud_pct = _daytime_cloud(db, plant, day, tz, intraday["weather_hourly"])
    if data.cloud_pct is None:  # no hourly weather: the daily mean (whole day, less exact)
        data.cloud_pct = (wx.get(day) or {}).get("cloud")
    data.sky = sky_label(data.cloud_pct)
    data.rain = rain_label(_rain_mm(db, plant, day, wx))

    cleanings = list(
        db.scalars(
            select(PanelCleaning.cleaned_on)
            .where(PanelCleaning.plant_id == plant.id, PanelCleaning.cleaned_on <= today)
            .order_by(PanelCleaning.cleaned_on)
        )
    )
    recent = [c for c in cleanings if c <= day and (day - c).days <= CLEANING_RECENT_DAYS]
    if recent:
        data.after_cleaning = (day - max(recent)).days
    events = list(
        db.scalars(
            select(PlantEvent)
            .where(PlantEvent.plant_id == plant.id, PlantEvent.happened_on <= today)
            .order_by(PlantEvent.happened_on, PlantEvent.id)
        )
    )
    data.day_events = [e.text for e in events if e.happened_on == day]

    # compare
    if state.compare != "none":
        cday, why = compare_day(state.compare, day, kwh, today, wx, cleanings)
        cmp_ = CompareData(state.compare, cday, missing=why)
        if cday is not None:
            if cday < first:
                cmp_.missing = f"no data for {_dm(cday)}"
            else:
                cmp_.curve = kr._curve(analytics.intraday(db, plant, cday), tz)
                cmp_.kwh = kwh.get(cday)
                if cmp_.kwh is None and not cmp_.curve:
                    cmp_.missing = f"no data for {_dm(cday)}"
                cmp_.morning, cmp_.afternoon = split_kwh(cmp_.kwh, cmp_.curve)
        data.compare = cmp_

    # shadow band from the last 14 clear-ish days up to this one
    if plant.latitude is not None and plant.longitude is not None:
        window = [day - timedelta(days=k) for k in range(30, -1, -1)]
        clear = sorted(d for d in clear_set(window, kwh, wx) if d < today)
        pick = clear[-SHADOW_CLEAR_DAYS:]
        if len(pick) >= SHADOW_MIN_DAYS:
            by_day = _readings_by_day(db, plant, pick[0], pick[-1], tz)
            curves = {d: by_day[d] for d in pick if len(by_day.get(d, [])) >= 24}
            tilt = plant.panel_tilt_deg if plant.panel_tilt_deg is not None else 18.0
            azim = plant.panel_azimuth_deg if plant.panel_azimuth_deg is not None else 0.0

            def poa(d: date, minute: float) -> float:
                t = datetime.combine(d, datetime.min.time(), tzinfo=tz) + timedelta(minutes=minute)
                return clear_sky_poa(plant.latitude, plant.longitude, tilt, azim, t)

            data.shadow = shadow_hours(curves, poa)

    # cursor
    minute = snap_cursor(state.cursor, data.curve, state.zoom)
    data.state = replace(state, cursor=minute)
    if minute is not None:
        w = next(w for m, w in data.curve if round(m) == minute)
        cur = Cursor(minute, w / 1000, energy_until(kwh.get(day), data.curve, minute))
        if data.compare and data.compare.curve:
            cw = power_at(data.compare.curve, minute)
            if cw is not None:
                cur.compare_kw = cw / 1000
                cur.compare_pct = pct_change(w, cw) if cw > 50 else None
        data.cursor = cur

    # "events this week": the 7 days before the day through the Sunday of its week, so a Monday
    # still shows the weekend's cleaning that its header line mentions
    sunday = monday + timedelta(days=6)
    since = day - timedelta(days=7)
    window = [start + timedelta(days=k) for k in range((end - start).days + 1)]
    clear_all = clear_set(window, kwh, wx)
    last_complete = today - timedelta(days=1)
    rows: list[EventRow] = []
    for c in cleanings:
        if since <= c <= sunday:
            rows.append(EventRow(c, "Panels cleaned", effect_text(c, kwh, clear_all, last_complete)[0]))
    for e in events:
        if since <= e.happened_on <= sunday:
            rows.append(
                EventRow(e.happened_on, e.text, effect_text(e.happened_on, kwh, clear_all, last_complete)[0])
            )
    bill = db.scalar(
        select(UtilityBill)
        .where(UtilityBill.plant_id == plant.id)
        .order_by(desc(UtilityBill.bill_month))
        .limit(1)
    )
    if bill is not None and bill.due_date is not None and since <= bill.due_date <= sunday:
        amount = bill.amount_payable if bill.amount_payable is not None else bill.current_bill
        text = "Bill due" + (
            f" {kr.fmt_money(amount, plant.currency or 'INR')}" if amount is not None else ""
        )
        rows.append(EventRow(bill.due_date, text))
    data.events = sorted(rows, key=lambda r: r.day)
    return data


def legend_scale(lowest: float | None, best: float | None) -> tuple[float, float]:
    """(lowest swatch, step) of the calendar's 4 swatches, in whole kWh, spanning the month's own
    lowest to best day (lowest 4.8, best 15.4 -> 5, 8, 11, 14)."""
    if not best or best <= 0:
        return 5.0, 3.0
    lo = max(0, round(lowest if lowest is not None else best / 3))
    step = max(1, round((best - lo) / 3.3))
    return float(lo), float(step)


def cell_grey(v: float, scale: tuple[float, float]) -> int:
    """Darker = more: one swatch step = 3 grey levels, from FAINT at the lowest swatch down to 51."""
    lo, step = scale
    g = FAINT - (v - lo) / step * 51
    return int(min(FAINT, max(51, round(g / 17) * 17)))


def collect_month(db: Session, plant: Plant, state: State, now: datetime | None = None) -> MonthData:
    tz = ZoneInfo(plant.timezone or "UTC")
    today = plant_today(plant, now)
    first = first_data_day(db, plant) or today
    state = clamp(state, first, today)
    m0 = state.day
    m1 = add_months(m0, 1) - timedelta(days=1)
    data = MonthData(state=state, today=today, first=first)
    kwh, _ = _daily(db, plant, m0, min(m1, today), today)
    data.today_kwh = kwh.pop(today, None)  # today is partial: shown, but not in the month's figures
    data.days = kwh
    past = [m0 + timedelta(days=i) for i in range((min(m1, today - timedelta(days=1)) - m0).days + 1)]
    past = [d for d in past if d >= first]
    data.missing = sum(1 for d in past if d not in kwh)
    if kwh:
        data.total = sum(kwh.values())
        data.avg = data.total / len(kwh)
        data.best = max(kwh.items(), key=lambda p: (p[1], p[0]))
        data.lowest = min(kwh.items(), key=lambda p: (p[1], p[0]))
        data.scale = legend_scale(data.lowest[1], data.best[1])
    data.notes = _month_notes(db, plant, data, tz, m0, m1)
    return data


def _month_notes(db: Session, plant: Plant, data: MonthData, tz: ZoneInfo, m0: date, m1: date) -> list[str]:
    """Up to two short notes from the data: the lowest day with its sky and rain, and the change from
    the first to the last week. A cause is only named when the Health performance check agrees."""
    notes: list[str] = []
    if data.lowest and data.avg and len(data.days) >= 3 and data.lowest[1] < 0.85 * data.avg:
        d, v = data.lowest
        wx = _weather(db, plant, d, d)
        cloud = _daytime_cloud(db, plant, d, tz, analytics.intraday(db, plant, d)["weather_hourly"])
        parts = []
        if cloud is not None:
            parts.append(f"{cloud:.0f}% cloud")
        rain = rain_label(_rain_mm(db, plant, d, wx))
        if rain:
            parts.append(rain)
        line = f"{_dm(d)}: {kr.fmt_kwh(v)} kWh lowest"
        if cloud is not None:
            line = f"{_dm(d)}: {kr.fmt_kwh(v)} kWh — {sky_label(cloud)} ({', '.join(parts)})"
        elif rain:
            line += f" ({rain})"
        notes.append(line)
    ordered = [data.days[d] for d in sorted(data.days)]
    trend = kp.trend_pct(ordered) if len(ordered) >= 10 else None
    if trend is not None:
        a = [v for v in ordered[:7]]
        b = [v for v in ordered[-7:]]
        fa, fb = sum(a) / len(a), sum(b) / len(b)
        line = f"First week {kr.fmt_kwh(fa)} → last week {kr.fmt_kwh(fb)} kWh/day ({signed_pct(trend)})"
        if abs(trend) >= 5:
            end = min(m1, data.today - timedelta(days=1))
            perf = _perf(db, plant, end)
            if perf.verdict == "degraded" and trend < 0:
                line += ": more than the season explains (Health check: dust or shade likely)"
            elif perf.verdict == "normal":
                line += ": in line with the season (Health check normal)"
        notes.append(line)
    return notes


def _perf(db: Session, plant: Plant, end: date) -> kp.PerfCheck:
    start = end - timedelta(days=kp.WINDOW_DAYS - 1)
    kwh, _ = _daily(db, plant, start, end, end + timedelta(days=1))  # complete days only
    wx = _weather(db, plant, start, end)
    cleaning = db.scalar(
        select(func.max(PanelCleaning.cleaned_on)).where(
            PanelCleaning.plant_id == plant.id, PanelCleaning.cleaned_on <= end
        )
    )
    days = [start + timedelta(days=i) for i in range(kp.WINDOW_DAYS)]
    return kp.performance_check([(d, kwh.get(d), (wx.get(d) or {}).get("gti")) for d in days], cleaning)


# --------------------------------------------------------------------------- drawing


def _chevron(c: kr.Canvas, x: float, y: float, direction: int, fill=WHITE):
    dx = 14 * direction
    pts = [
        ((x - dx) * c.sx, (y - 18) * c.sy),
        ((x + dx) * c.sx, y * c.sy),
        ((x - dx) * c.sx, (y + 18) * c.sy),
    ]
    c.d.line(pts, fill=fill, width=max(2, round(8 * c.sf)), joint="curve")


def _header(c: kr.Canvas, title: str, line: str, can_back: bool, can_fwd: bool):
    c.rect(0, 0, BASE_W, HEADER_H, fill=BLACK)
    if can_back:
        _chevron(c, 68, 74, -1)
    if can_fwd:
        _chevron(c, BASE_W - 68, 74, 1)
    c.text(BASE_W / 2, 80, title, c.fit(title, 54, True, BASE_W - 260), True, anchor="ms", fill=WHITE)
    if line:
        size = max(22.0, c.fit(line, 28, False, BASE_W - 200))
        line = c.ellipsize(line, size, False, BASE_W - 200)
        c.text(BASE_W / 2, 124, line, size, anchor="ms", fill=WHITE)


def _footer(c: kr.Canvas, text: str):
    c.hline(1382, width=4)
    c.text(M, 1428, text, c.fit(text, 26, False, R - M))


def _day_line(d: DayData) -> str:
    parts = []
    if d.sky:
        parts.append(d.sky + (f", {d.rain}" if d.rain else ""))
    elif d.rain:
        parts.append(d.rain)
    if d.after_cleaning is not None:
        n = d.after_cleaning
        parts.append("cleaned this day" if n == 0 else f"{n} day{'s' if n > 1 else ''} after cleaning")
    parts.extend(d.day_events)
    if d.partial:
        parts.append("so far")
    return " · ".join(parts)


def _clip(curve: list[tuple[float, float]], x0: float, x1: float) -> list[tuple[float, float]]:
    """The part of a curve inside [x0, x1], with interpolated points on the window edges (never
    across a gap in the readings)."""

    def at(a: tuple[float, float], b: tuple[float, float], m: float) -> tuple[float, float]:
        return m, a[1] + (b[1] - a[1]) * (m - a[0]) / (b[0] - a[0])

    out: list[tuple[float, float]] = []
    for i, p in enumerate(curve):
        prev = curve[i - 1] if i > 0 else None
        close = prev is not None and p[0] - prev[0] <= kr.GAP_MIN
        if x0 <= p[0] <= x1:
            if prev is not None and prev[0] < x0 and close:
                out.append(at(prev, p, x0))
            out.append(p)
        elif p[0] > x1:
            if prev is not None and prev[0] <= x1 and close and prev[0] < x1:
                if prev[0] < x0:
                    out.append(at(prev, p, x0))
                out.append(at(prev, p, x1))
            break
    return out


def _summary(c: kr.Canvas, d: DayData):
    value = kr.fmt_kwh(d.kwh) if d.kwh is not None else "—"
    unit = "kWh so far" if d.partial else "kWh"
    hero_right = kr._value_unit(c, M, 232, value, 104, unit, 44, missing="No data")
    left_w = 0.0
    s = ""
    if d.forecast_kwh is not None:
        if d.partial:
            s = f"Forecast today ~{kr.fmt_kwh(d.forecast_kwh)} kWh"
        else:
            s = f"Forecast was {kr.fmt_kwh(d.forecast_kwh)} kWh"
            if d.forecast_pct is not None:
                s += f" · {signed_pct(d.forecast_pct)}"
    elif d.kwh is None:
        s = f"No readings for {_dm(d.state.day)}"
    if s:
        size = c.fit(s, 30, False, 520)
        c.text(M, 274, s, size)
        left_w = c.width(s, size)
    avail = R - max(hero_right, M + 400) - 28

    def right(y: float, s: str, bold: bool = False):
        room = min(avail, R - M - left_w - 30) if y > 250 else avail
        c.text(R, y, s, c.fit(s, 30, bold, room), bold, anchor="rs")

    if d.peak is not None:
        m, w = d.peak
        right(196, f"Peak {w / 1000:.2f} kW at {int(m) // 60:02d}:{int(m) % 60:02d}")
    if d.morning is not None and d.afternoon is not None:
        right(236, f"Morning {kr.fmt_kwh(d.morning)} · Afternoon {kr.fmt_kwh(d.afternoon)} kWh")
    cmp_ = d.compare
    if cmp_ is not None:
        if cmp_.missing:
            right(274, cmp_.missing, True)
        elif cmp_.day is not None:
            if None not in (d.morning, d.afternoon, cmp_.morning, cmp_.afternoon):
                dm = d.morning - cmp_.morning  # type: ignore[operator]
                da = d.afternoon - cmp_.afternoon  # type: ignore[operator]
                right(274, f"vs {_dm(cmp_.day)}: {signed(dm)} / {signed(da)} kWh", True)
            elif d.kwh is not None and cmp_.kwh is not None:
                right(274, f"vs {_dm(cmp_.day)}: {signed(d.kwh - cmp_.kwh)} kWh", True)
    c.hline(300, width=4)


def _day_chart(c: kr.Canvas, d: DayData):
    zoom = d.state.zoom
    x0, x1 = ZOOMS[zoom]
    left, right, top, bottom = CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM
    this = _clip(d.curve, x0, x1)
    other = _clip(d.compare.curve, x0, x1) if d.compare and d.compare.curve and not d.compare.missing else []
    y_max = kr.chart_y_max_kw(
        max((w for _, w in this), default=None), max((w for _, w in other), default=None)
    )
    step = 0.5 if y_max <= 4 else 1.0

    def px(m: float) -> float:
        return chart_x(m, zoom)

    def py(w: float) -> float:
        return bottom - (w / 1000) / y_max * (bottom - top)

    # shadow band first (underneath everything)
    for s0, s1 in d.shadow:
        a, b = max(s0, x0), min(s1, x1)
        if b > a:
            c.rect(px(a), top, px(b), bottom, fill=SHADE)
            mid = (px(a) + px(b)) / 2
            c.text(mid, top + 34, "shadow", c.fit("shadow", 26, False, px(b) - px(a) - 8), anchor="ms")
    k = 1
    while k * step <= y_max + 1e-9:
        y = py(k * step * 1000)
        c.hline(y, left, right, width=2, fill=FAINT)
        c.text(left - 14, y + 10, f"{k * step:g}", 28, anchor="rs")
        k += 1
    c.text(left - 14, bottom + 10, "0", 28, anchor="rs")
    every = 180 if zoom == "day" else 60
    for m in range(x0, x1 + 1, every):
        x = px(m)
        c.rect(x - 1.5, bottom, x + 1.5, bottom + 12, fill=BLACK)
        c.text(x, bottom + 42, f"{m // 60:02d}:00", 28, anchor="ms")

    # the day's grey fill first, then the compare day dashed over it, then the day's line on top
    base = bottom * c.sy
    segs = [[(px(m) * c.sx, py(w) * c.sy) for m, w in seg] for seg in kr.curve_segments(this)]
    for pts in segs:
        if len(pts) >= 2:
            c.d.polygon([(pts[0][0], base), *pts, (pts[-1][0], base)], fill=LIGHT)
    for seg in kr.curve_segments(other):
        if len(seg) >= 2:
            c.dashed([(px(m), py(w)) for m, w in seg], dash=12, gap=8, width=3.5)
    for pts in segs:
        if len(pts) >= 2:
            c.d.line(pts, fill=BLACK, width=max(2, round(5 * c.sf)), joint="curve")
        elif pts:
            r = 5 * c.sf
            c.d.ellipse((pts[0][0] - r, pts[0][1] - r, pts[0][0] + r, pts[0][1] + r), fill=BLACK)
    c.hline(bottom, left, right, width=4)
    if not this and not (other and not d.curve):  # (no day at all + a compare line: the summary says so)
        if d.curve:
            msg = "No readings in this part of the day"
        elif d.kwh is not None:
            msg = "Daily total only: no power curve"
        else:
            msg = "No readings for this day"
        c.rect(
            (left + right) / 2 - 300,
            (top + bottom) / 2 - 36,
            (left + right) / 2 + 300,
            (top + bottom) / 2 + 26,
            fill=WHITE,
        )
        c.text((left + right) / 2, (top + bottom) / 2 + 10, msg, 36, anchor="ms")

    legend_bottom = top
    if other or (d.compare and d.compare.day and not d.compare.missing):
        legend_bottom = _legend(c, d, right, top + 34)
    if d.cursor is not None:
        _cursor(c, d, px, py, legend_bottom)


def _legend(c: kr.Canvas, d: DayData, right: float, y: float) -> float:
    """Solid = this day, dashed = the compare day, right-aligned at the top of the chart."""
    assert d.compare is not None and d.compare.day is not None
    a, b = _dm(d.state.day), d.compare.label
    wa, wb = c.width(a, 28), c.width(b, 28)
    x_end = right - 10
    xb = x_end - wb
    xs2 = xb - 64
    xa = xs2 - 34 - wa
    xs1 = xa - 64
    c.rect(xs1 - 12, y - 26, x_end + 6, y + 8, fill=WHITE)
    c.rect(xs1, y - 11, xs1 + 50, y - 6, fill=BLACK)
    c.text(xa, y, a, 28)
    c.dashed([(xs2, y - 8.5), (xs2 + 50, y - 8.5)], dash=10, gap=7, width=3.5)
    c.text(xb, y, b, 28)
    return y + 14


def readout_box(
    mx: float,
    my: float,
    w: float,
    h: float,
    bounds: tuple[float, float, float, float],
    avoid: list[tuple[float, float]] | None = None,
) -> tuple[float, float]:
    """Top-left of the readout box. Candidates: right-below the marker, right-above, left-below,
    left-above, then the chart's top-left and top-right corners; only those inside ``bounds`` (left,
    top, right, bottom) and clear of the marker count. With ``avoid`` (the curves' points) the one
    covering the fewest points wins, earlier candidates on ties; clamped into the bounds if none fits."""
    left, top, right, bottom = bounds
    gap_x, gap_y = 24.0, 36.0
    best: tuple[int, float, float] | None = None
    for x, y in (
        (mx + gap_x, my + gap_y),
        (mx + gap_x, my - gap_y - h),
        (mx - gap_x - w, my + gap_y),
        (mx - gap_x - w, my - gap_y - h),
        (left + 8, top),
        (right - 8 - w, top),
    ):
        if not (left <= x and x + w <= right and top <= y and y + h <= bottom):
            continue
        if x - 16 <= mx <= x + w + 16 and y - 16 <= my <= y + h + 16:
            continue  # never over the marker
        covered = sum(
            1 for px_, py_ in avoid or () if x - 6 <= px_ <= x + w + 6 and y - 6 <= py_ <= y + h + 6
        )
        if best is None or covered < best[0]:
            best = (covered, x, y)
        if not avoid or covered == 0:
            break
    if best is not None:
        return best[1], best[2]
    x = min(max(mx + gap_x, left), right - w)
    y = min(max(my + gap_y, top), bottom - h)
    return x, y


def _cursor(c: kr.Canvas, d: DayData, px, py, legend_bottom: float):
    cur = d.cursor
    assert cur is not None
    x, y = px(cur.minute), py(cur.kw * 1000)
    c.rect(x - 2, max(legend_bottom + 12, CHART_TOP + 50), x + 2, CHART_BOTTOM, fill=BLACK)
    c.circle(x, y, 10, fill=WHITE, outline=BLACK, width=3.5)
    lines = [(f"{cur.minute // 60:02d}:{cur.minute % 60:02d}  {cur.kw:.2f} kW", 32, True)]
    if cur.kwh_so_far is not None:
        lines.append((f"{kr.fmt_kwh(cur.kwh_so_far)} kWh so far", 28, False))
    cmp_ = d.compare
    if cmp_ is not None and cmp_.day is not None and not cmp_.missing:
        if cur.compare_kw is not None:
            s = f"{_dm(cmp_.day)}: {cur.compare_kw:.2f} kW"
            if cur.compare_pct is not None:
                s += f" ({signed_pct(cur.compare_pct)})"
        else:
            s = f"{_dm(cmp_.day)}: no reading then"
        lines.append((s, 28, False))
    w = max(c.width(s, size, bold) for s, size, bold in lines) + 30
    h = 30 + 44 * len(lines) - 8
    curves = list(d.curve)
    if cmp_ is not None and cmp_.curve and not cmp_.missing:
        curves += cmp_.curve
    avoid = [(px(m), py(wt)) for m, wt in curves]
    bounds = (CHART_LEFT + 4, legend_bottom + 8, CHART_RIGHT - 4, CHART_BOTTOM - 6)
    bx, by = readout_box(x, y, w, h, bounds, avoid)
    c.rect(bx, by, bx + w, by + h, fill=WHITE, outline=BLACK, width=3)
    for i, (s, size, bold) in enumerate(lines):
        c.text(bx + 14, by + 42 + 44 * i, s, size, bold)


def _buttons(c: kr.Canvas, d: DayData):
    for name, x0, x1 in BUTTONS:
        if name == "compare":
            label = (
                "Compare ▸"
                if d.state.compare == "none"
                else f"{COMPARE_NAMES[d.state.compare].capitalize()} ▸"
            )
            active = False
        else:
            label = {"morning": "Morning", "day": "Whole day", "afternoon": "Afternoon"}[name]
            active = d.state.zoom == name
        c.rect(x0, BUTTONS_TOP, x1, BUTTONS_BOTTOM, fill=BLACK if active else WHITE, outline=BLACK, width=3)
        size = c.fit(label, 30, True, x1 - x0 - 24)
        c.text((x0 + x1) / 2, 1066, label, size, True, anchor="ms", fill=WHITE if active else BLACK)
    # the compare cycle, the current mode in bold. Pieces start with ink (Canvas.text aligns the
    # first inked pixel), so the spaces around the arrows are added as advances instead.
    x, y, size = float(M), 1140, 24
    space = c.width(" ", size)
    c.text(x, y, "Compare:", size)
    x += c.width("Compare:", size) + space
    for i, mode in enumerate(COMPARES):
        name = COMPARE_NAMES[mode]
        bold = mode == d.state.compare
        c.text(x, y, name, size, bold)
        x += c.width(name, size, bold) + space
        if i < len(COMPARES) - 1:
            c.text(x, y, "→", size)
            x += c.width("→", size) + space
    c.hline(1170, width=3, fill=FAINT)


def _events(c: kr.Canvas, d: DayData):
    c.text(M, 1222, "EVENTS THIS WEEK", 30, True)
    rows = d.events
    if not rows:
        c.text(M, 1272, "Nothing logged this week", 28)
        return
    shown = rows if len(rows) <= 3 else rows[:2]
    for i, row in enumerate(shown):
        y = 1272 + 44 * i
        c.text(M, y, _dm(row.day), 28, True)
        note_w = c.width(row.note, 28) if row.note else 0
        avail = R - 176 - (note_w + 24 if note_w else 0)
        c.text(176, y, c.ellipsize(row.text, 28, False, avail), 28)
        if row.note:
            c.text(R, y, row.note, 28, anchor="rs")
    if len(rows) > 3:
        c.text(M, 1272 + 88, f"+ {len(rows) - 2} more this week", 28)


def draw_day(c: kr.Canvas, d: DayData):
    s = d.state
    title = f"{s.day:%a} {s.day.day} {s.day:%b}"
    if s.day.year != d.today.year:
        title += f" {s.day.year}"
    _header(c, title, _day_line(d), s.day > d.first, s.day < d.today)
    _summary(c, d)
    _day_chart(c, d)
    c.hline(990, width=4)
    _buttons(c, d)
    _events(c, d)
    _footer(c, "Tap chart = read value · ‹ › = day · header = back to Today")


def _month_line(m: MonthData) -> str:
    if m.total is None:
        return "no data this month" if m.state.day <= m.today else ""
    parts = [f"{kp.whole_kwh(m.total)} kWh" + (" so far" if m.state.day == m.today.replace(day=1) else "")]
    if m.avg is not None:
        parts.append(f"avg {kr.fmt_kwh(m.avg)}/day")
    if m.best and m.lowest and len(m.days) > 1:
        parts.append(f"best {kr.fmt_kwh(m.best[1])}")
        parts.append(f"lowest {kr.fmt_kwh(m.lowest[1])}")
    if m.missing:
        parts.append(f"{m.missing} day{'s' if m.missing > 1 else ''} missing")
    return " · ".join(parts)


def _wrap(c: kr.Canvas, s: str, size: float, max_w: float) -> list[str]:
    words, lines, cur = s.split(" "), [], ""
    for w in words:
        nxt = f"{cur} {w}".strip()
        if c.width(nxt, size) <= max_w or not cur:
            cur = nxt
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def draw_month(c: kr.Canvas, m: MonthData):
    first = m.state.day
    _header(
        c,
        f"{first:%B %Y}",
        _month_line(m),
        first > m.first.replace(day=1),
        first < m.today.replace(day=1),
    )
    cw = COL_PITCH - GRID_GAP
    for i, name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
        c.text(GRID_LEFT + COL_PITCH * i + cw / 2, 210, name, 28, True, anchor="ms")
    for d, x0, y0 in month_cells(first):
        if d > m.today or d < m.first:
            continue  # not yet / before the first data: no cell
        x1, y1 = x0 + cw, y0 + CELL_H
        v = m.days.get(d)
        if d == m.today:
            c.rect(x0, y0, x1, y1, fill=WHITE, outline=BLACK, width=4)
            c.text(x0 + 10, y0 + 36, str(d.day), 26, True)
            if m.today_kwh is not None:
                c.text((x0 + x1) / 2, y0 + 104, kr.fmt_kwh(m.today_kwh), 34, anchor="ms")
            continue
        if v is None:
            c.rect(x0, y0, x1, y1, fill=WHITE, outline=LIGHT, width=2)
            c.text(x0 + 10, y0 + 36, str(d.day), 26, True, fill=MID)
            continue
        grey = cell_grey(v, m.scale)
        ink = WHITE if grey < 128 else BLACK
        c.rect(x0, y0, x1, y1, fill=grey, outline=BLACK, width=2)
        c.text(x0 + 10, y0 + 36, str(d.day), 26, True, fill=ink)
        c.text((x0 + x1) / 2, y0 + 104, kr.fmt_kwh(v), 36, True, anchor="ms", fill=ink)

    rows = grid_rows(first)
    y = GRID_TOP + ROW_PITCH * (rows - 1) + CELL_H + 46
    c.text(M, y + 30, "lighter = less kWh", 28)
    lo, step = m.scale
    for i in range(4):
        v = lo + step * i
        x0 = 421 + 130 * i
        g = cell_grey(v, m.scale)
        c.rect(x0, y, x0 + 109, y + 40, fill=g, outline=BLACK, width=2)
        c.text(x0 + 54.5, y + 30, f"{v:g}", 24, True, anchor="ms", fill=WHITE if g < 128 else BLACK)
    rule = y + 72
    c.hline(rule, width=4)
    ty = rule + 46
    for note in m.notes:
        for line in _wrap(c, note, 30, R - M):
            if ty > 1350:
                break
            c.text(M, ty, line, 30)
            ty += 45
    if not m.days and m.today_kwh is None:
        c.text(BASE_W / 2, 700, "No data for this month", 44, True, anchor="ms")
    _footer(c, "Tap a day = open it · ‹ › = month · header = back to Today")


def draw_empty(c: kr.Canvas):
    _header(c, "Explore", "", False, False)
    c.text(BASE_W / 2, 700, "No data yet", 100, True, anchor="ms")
    _footer(c, "header = back to Today")


# --------------------------------------------------------------------------- render + cache


def render(
    db: Session,
    plant: Plant,
    state: State,
    *,
    width: int = BASE_W,
    height: int = BASE_H,
    rotate: int = 0,
    now: datetime | None = None,
) -> tuple[bytes, State]:
    """The PNG of ``state`` and the state actually shown (clamped, cursor snapped)."""
    c = kr.Canvas(width, height)
    if first_data_day(db, plant) is None:
        draw_empty(c)
        return kr.to_png(c.img, rotate), state
    if state.view == "month":
        m = collect_month(db, plant, state, now)
        draw_month(c, m)
        return kr.to_png(c.img, rotate), m.state
    d = collect_day(db, plant, state, now)
    draw_day(c, d)
    return kr.to_png(c.img, rotate), d.state


def week_months(db: Session, plant: Plant) -> list[date]:
    """The BY MONTH rows of the Week page (same query as the page)."""
    items = analytics.monthly_series(db, plant)["items"][-4:]
    return [date.fromisoformat(it["month"] + "-01") for it in items]


png_cache = kr.PngCache(ttl_seconds=CACHE_TTL_S, max_entries=64)
