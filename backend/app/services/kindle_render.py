"""Kindle e-ink dashboard: one 8-bit grayscale PNG per plant, drawn with Pillow.

The numbers come from the existing services (``analytics.summary`` / ``intraday`` / ``savings``,
stored forecasts and anomalies); this module only selects and draws them. Provenance rules apply
as everywhere else: synthetic rows are excluded by the analytics services, forecasts from models
trained on synthetic data are not shown, and stale readings are flagged rather than shown as "now".

Layout is designed for a Kindle Paperwhite 3 (1072x1448 portrait, 300 ppi, 16 grey levels) and
read from across a room: few items, very large numbers, black on white, no thin grey text.
Other sizes scale proportionally.
"""

from __future__ import annotations

import calendar
import io
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.db.models import DataSource, Forecast, ModelVersion, Plant, WeatherHourly, WeatherKind
from app.services import analytics
from app.services import bills as bills_svc

FONT_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
BASE_W, BASE_H = 1072, 1448

# A reading older than this is not "now" (SEMS is polled every 15 min, so 45 min = 3 missed polls).
STALE_AFTER_MIN = 45
# Refresh schedule of kindle/solar_dashboard.sh, used for "Next refresh" when the device does not
# send X-Next-Refresh: every 15 min from 06:00 to 19:30, once at 21:00, then 06:00 next morning.
SCHEDULE_FIRST_MIN, SCHEDULE_LAST_MIN, SCHEDULE_EVENING_MIN, SCHEDULE_STEP_MIN = (
    6 * 60,
    19 * 60 + 30,
    21 * 60,
    15,
)
# The calm screen shows a big "Next update HH:MM" only when it is far away (evening and night)
FAR_REFRESH_MIN = 30

# Pace of today against today's forecast: none before 08:30 (too early to say) or while less than
# 0.5 kWh is expected; within ±10 % of the expected energy is "On track".
PACE_FROM_MIN = 8 * 60 + 30
PACE_MIN_EXPECTED_KWH = 0.5
PACE_TOLERANCE = 0.10
# Power curves are never drawn across a gap longer than this (minutes): missing data stays visible
GAP_MIN = 15

# Touch pages, in tap order (the Kindle flips with the left/right edges and wraps around)
PAGES = ("today", "week", "savings", "health")

# The TODAY SO FAR block of the Today page (design units, between the header rule and NOW): a tap
# here opens Explore for today (see kindle_explore)
TODAY_BLOCK_TOP, TODAY_BLOCK_BOTTOM = 195.0, 548.0

# e-ink palette (multiples of 17 = exact 16-level greys)
BLACK, DARK, MID, LIGHT, FAINT, WHITE = 0, 68, 136, 187, 221, 255


# --------------------------------------------------------------------------- data


@dataclass
class Snapshot:
    plant_name: str
    now_local: datetime
    has_data: bool = False
    night: bool = False
    predawn: bool = False  # night mode before sunrise: show yesterday + today's forecast
    offline: bool = False  # spare copy the Kindle shows when it cannot reach the server
    sunrise: datetime | None = None
    sunset: datetime | None = None
    currency: str = "INR"
    capacity_kw: float | None = None
    today_kwh: float | None = None
    today_is_partial: bool = False
    yesterday_kwh: float | None = None
    lifetime_kwh: float | None = None  # all real (non-synthetic) daily rows
    data_since: date | None = None  # first day those rows cover
    now_kw: float | None = None  # only when the latest reading is fresh
    reading_age_min: int | None = None  # age of the latest real reading (None = no readings)
    stale: bool = False
    asleep: bool = False  # inverter offline because it is dark: normal, not a data problem
    last_reading_at: datetime | None = None
    curve: list[tuple[float, float]] = field(default_factory=list)  # (local minute of day, W)
    curve_sources: list[str] = field(default_factory=list)
    peak_w: float | None = None
    peak_at: str | None = None
    forecast: dict[str, Any] | None = None  # for tomorrow (or today when predawn)
    forecast_hidden_reason: str | None = None
    month_kwh: float | None = None
    month_savings: float | None = None
    month_savings_note: str | None = None  # why there is no estimate
    # Savings to date as on the web Overview: measured from uploaded bills, tariff estimate for the
    # days no bill covers yet (since the last meter reading). None without bills with savings.
    saved_to_date: float | None = None
    saved_measured: float | None = None
    saved_estimated: float | None = None
    bill_status: tuple[str, str] | None = None  # ("ok" | "due" | "none", text)
    # Today against today's forecast (the forecast is hidden like ``forecast`` when its model was
    # trained on synthetic data; then there is no bar and no pace).
    today_forecast: dict[str, Any] | None = None
    today_forecast_hidden_reason: str | None = None
    expected_by_now: float | None = None  # kWh today's forecast expects by now
    expected_basis: str | None = None  # "yesterday" (its curve's shape) | "clear-sky" (sine day)
    pace_status: str | None = None  # "On track" | "Ahead" | "Behind" | None (too early / no forecast)
    yesterday_curve: list[tuple[float, float]] = field(default_factory=list)  # (local minute, W)
    sky: list[tuple[int, float]] = field(default_factory=list)  # (local hour, cloud cover %)
    week: list[tuple[date, float | None]] = field(default_factory=list)  # 7 previous days + today
    page: str = "today"  # one of PAGES
    page_data: Any = None  # the Week / Savings / Health page's data (kindle_pages)


def sun_times(day: date, lat: float, lon: float, tz: ZoneInfo) -> tuple[datetime, datetime] | None:
    """Sunrise and sunset (NOAA general solar position formulas, accurate to ~1-2 minutes)."""
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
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
    phi = math.radians(lat)
    cos_ha = math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl)) - math.tan(phi) * math.tan(
        decl
    )
    if not -1 <= cos_ha <= 1:
        return None  # polar day / night
    ha = math.degrees(math.acos(cos_ha))
    midnight = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    rise = midnight + timedelta(minutes=720 - 4 * (lon + ha) - eqtime)
    sett = midnight + timedelta(minutes=720 - 4 * (lon - ha) - eqtime)
    return rise.astimezone(tz), sett.astimezone(tz)


def _sun(plant: Plant, day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    sun = sun_times(day, plant.latitude, plant.longitude, tz) if plant.latitude is not None else None
    if sun is None:  # no location set: a conservative tropical default
        base = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        sun = (base + timedelta(hours=6), base + timedelta(hours=18, minutes=30))
    return sun


def inverter_asleep(
    last: datetime, now: datetime, sunrise: datetime, sunset: datetime, prev_sunset: datetime
) -> bool:
    """No new readings because it is dark, not because data stopped.

    The inverter goes offline after sunset and SEMS keeps the last timestamp, so readings stop
    around sunset. That is normal in the evening, overnight and in the first 90 min after sunrise
    (the inverter wakes when there is enough light). Readings that stopped earlier in the day
    are still a real gap.
    """
    grace = timedelta(minutes=60)
    if now >= sunset:
        return last >= sunset - grace
    if now < sunrise + timedelta(minutes=90):
        return last >= prev_sunset - grace
    return False


def _when(t: datetime, now: datetime) -> str:
    if t.date() == now.date():
        return f"{t:%H:%M}"
    if t.date() == now.date() - timedelta(days=1):
        return f"yesterday {t:%H:%M}"
    return f"{t.day} {t:%b} {t:%H:%M}"


def _refresh_is_far(now_local: datetime, refresh: str) -> bool:
    h, m = (int(x) for x in refresh.split(":"))
    gap = (h * 60 + m) - (now_local.hour * 60 + now_local.minute)
    return gap % 1440 > FAR_REFRESH_MIN


def calm(snap: Snapshot) -> bool:
    """The calm screen (generated today + total generated): at night, when there is no live data
    in daylight (inverter or SEMS not reporting), and on the Kindle's offline copy."""
    return snap.night or snap.stale or snap.offline


def next_refresh(now_local: datetime) -> str:
    m = now_local.hour * 60 + now_local.minute
    if m < SCHEDULE_FIRST_MIN:
        nxt = SCHEDULE_FIRST_MIN
    elif m < SCHEDULE_LAST_MIN:
        nxt = (m // SCHEDULE_STEP_MIN + 1) * SCHEDULE_STEP_MIN
    elif m < SCHEDULE_EVENING_MIN:
        nxt = SCHEDULE_EVENING_MIN
    else:
        nxt = SCHEDULE_FIRST_MIN
    return f"{nxt // 60:02d}:{nxt % 60:02d}"


def _add_month(d: date) -> date:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def bill_status(bills: list[Any], today: date) -> tuple[str, str]:
    """Has the latest electricity bill been uploaded?

    MSEDCL bills come about once a month on a similar date, and a bill's month is the month of
    its bill date. The next bill is expected one month after the latest bill's date (or 5 days
    after its meter reading when the date is missing); once that day has passed without it, the
    uploaded bill's month is behind and a reminder is shown.
    """
    if not bills:
        return "none", "No electricity bill uploaded yet"
    latest = max(bills, key=lambda b: b.bill_month)
    issued = latest.bill_date or latest.reading_to + timedelta(days=5)
    expected = _add_month(issued)
    if today >= expected:
        return "due", f"{expected:%B} bill not uploaded yet"
    return "ok", f"{latest.bill_month:%B} bill uploaded"


def _forecast_for(db: Session, plant: Plant, target: date) -> tuple[dict[str, Any] | None, str | None]:
    """Latest stored forecast for ``target``; hidden when its model was trained on synthetic data."""
    row = db.execute(
        select(Forecast, ModelVersion.data_sources)
        .outerjoin(ModelVersion, ModelVersion.id == Forecast.model_version_id)
        .where(Forecast.plant_id == plant.id, Forecast.target_date == target)
        .order_by(desc(Forecast.issued_at))
        .limit(1)
    ).first()
    if row is None:
        return None, None
    fc, sources = row
    if sources and DataSource.SYNTHETIC.value in sources:
        return None, "model trained on demo data"
    return {
        "target_date": fc.target_date,
        "predicted_kwh": fc.predicted_kwh,
        "lower_kwh": fc.lower_kwh,
        "upper_kwh": fc.upper_kwh,
        "weather_input_kind": fc.weather_input_kind,
    }, None


# --------------------------------------------------------------------------- pace, scale, sky


def curve_segments(curve: list[tuple[float, float]], gap: float = GAP_MIN) -> list[list[tuple[float, float]]]:
    """Split a (minute, W) curve wherever readings are more than ``gap`` minutes apart."""
    segments: list[list[tuple[float, float]]] = []
    last: float | None = None
    for m, w in curve:
        if last is None or m - last > gap:
            segments.append([])
        segments[-1].append((m, w))
        last = m
    return segments


def curve_energy_kwh(curve: list[tuple[float, float]], until: float | None = None) -> float:
    """Energy under a (minute, W) curve (trapezoids, not across gaps), optionally up to ``until``."""
    wh_min = 0.0
    for seg in curve_segments(curve):
        for (m0, w0), (m1, w1) in zip(seg, seg[1:], strict=False):
            if until is not None and m0 >= until:
                break
            if until is not None and m1 > until:
                w1 = w0 + (w1 - w0) * (until - m0) / (m1 - m0)
                m1 = until
            wh_min += (w0 + w1) / 2 * (m1 - m0)
    return wh_min / 60 / 1000


def usable_day_curve(curve: list[tuple[float, float]], rise_min: float, set_min: float) -> bool:
    """A whole day's curve whose shape can stand for today's: at least 0.5 kWh, starting within
    2.5 h of sunrise, ending within 2.5 h of sunset and with no hole longer than an hour."""
    if len(curve) < 2 or curve_energy_kwh(curve) < 0.5:
        return False
    if curve[0][0] > rise_min + 150 or curve[-1][0] < set_min - 150:
        return False
    return all(b[0] - a[0] <= 60 for a, b in zip(curve, curve[1:], strict=False))


def clear_sky_share(at_min: float, rise_min: float, set_min: float) -> float:
    """Share of a clear day's energy produced by ``at_min``: power ~ sin between sunrise and
    sunset, so the share is (1 - cos(pi * f)) / 2 with f the fraction of daylight gone."""
    if set_min <= rise_min or at_min <= rise_min:
        return 0.0
    if at_min >= set_min:
        return 1.0
    return (1 - math.cos(math.pi * (at_min - rise_min) / (set_min - rise_min))) / 2


def expected_share(
    at_min: float, yesterday: list[tuple[float, float]], rise_min: float, set_min: float
) -> tuple[float, str]:
    """Share of today's energy expected by ``at_min``: yesterday's energy up to the same local time
    divided by yesterday's total, or a clear-sky day's share when yesterday has no usable curve."""
    if usable_day_curve(yesterday, rise_min, set_min):
        return curve_energy_kwh(yesterday, at_min) / curve_energy_kwh(yesterday), "yesterday"
    return clear_sky_share(at_min, rise_min, set_min), "clear-sky"


def pace_status(today_kwh: float | None, expected_kwh: float | None, now_min: float) -> str | None:
    if today_kwh is None or expected_kwh is None:
        return None
    if now_min < PACE_FROM_MIN or expected_kwh < PACE_MIN_EXPECTED_KWH:
        return None
    if today_kwh > expected_kwh * (1 + PACE_TOLERANCE):
        return "Ahead"
    if today_kwh < expected_kwh * (1 - PACE_TOLERANCE):
        return "Behind"
    return "On track"


def chart_y_max_kw(today_peak_w: float | None, yesterday_peak_w: float | None) -> float:
    """Top of the power axis: the higher of today's and yesterday's peak plus 25 % headroom,
    rounded up to 0.5 kW, at least 1 kW (not the plant capacity: the curve should fill the chart)."""
    peak_kw = max(today_peak_w or 0.0, yesterday_peak_w or 0.0) / 1000 * 1.25
    return max(1.0, math.ceil(peak_kw / 0.5 - 1e-9) * 0.5)


def sky_icon(cloud_pct: float) -> str:
    if cloud_pct < 10:
        return "sun"
    if cloud_pct < 30:
        return "sun_outline"
    if cloud_pct < 70:
        return "partly"
    return "cloud"


def week_average(week: list[tuple[date, float | None]]) -> float | None:
    """Average of the full days in the week strip (the last entry is today, left out)."""
    vals = [v for _, v in week[:-1] if v is not None]
    return sum(vals) / len(vals) if vals else None


def _curve(day: dict[str, Any], tz: ZoneInfo) -> list[tuple[float, float]]:
    out = []
    for r in day["readings"]:
        if r["power_w"] is None:
            continue
        t = datetime.fromisoformat(r["ts"]).astimezone(tz)
        out.append((t.hour * 60 + t.minute + t.second / 60, float(r["power_w"])))
    return out


def _sky(
    db: Session, plant: Plant, day: date, tz: ZoneInfo, observed: list[dict[str, Any]], hours: range
) -> list[tuple[int, float]]:
    """Cloud cover per local hour of ``day``: observed where stored, else the latest issued forecast
    for that hour (one query; the observed rows come from ``analytics.intraday``)."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=tz).astimezone(UTC)
    rows = db.execute(
        select(WeatherHourly.ts, WeatherHourly.cloud_cover)
        .where(
            WeatherHourly.plant_id == plant.id,
            WeatherHourly.kind == WeatherKind.FORECAST,
            WeatherHourly.ts >= start,
            WeatherHourly.ts < start + timedelta(days=1),
        )
        .distinct(WeatherHourly.ts)
        .order_by(WeatherHourly.ts, desc(WeatherHourly.issued_at))
    ).all()
    by_hour: dict[int, float] = {}
    for ts, cloud in rows:
        if cloud is not None:
            by_hour[ts.astimezone(tz).hour] = float(cloud)
    for w in observed:
        if w["cloud_cover"] is not None:
            by_hour[datetime.fromisoformat(w["ts"]).astimezone(tz).hour] = float(w["cloud_cover"])
    return [(h, by_hour[h]) for h in hours if h in by_hour]


def _week(db: Session, plant: Plant, today: date, today_kwh: float | None) -> list[tuple[date, float | None]]:
    """The 7 previous days and today from real (non-synthetic) daily rows; missing days are None."""
    series = analytics.daily_series(db, plant, today - timedelta(days=7), today)
    kwh = {date.fromisoformat(it["date"]): it["generation_kwh"] for it in series["items"]}
    days = [today - timedelta(days=k) for k in range(7, -1, -1)]
    out = [(d, kwh.get(d)) for d in days]
    if today_kwh is not None:
        out[-1] = (today, today_kwh)
    return out


def collect(db: Session, plant: Plant, now: datetime | None = None, page: str = "today") -> Snapshot:
    """Everything one screen needs. The header data (and whether the calm screen is due) is always
    read; the rest only for the page asked for, so each of the Kindle's four page requests stays
    small. When the calm screen is due every page gets it (it has no other pages)."""
    if page not in PAGES:
        raise ValueError(f"unknown page {page!r}")
    tz = ZoneInfo(plant.timezone or "UTC")
    now_local = (now or datetime.now(UTC)).astimezone(tz)
    s = analytics.summary(db, plant, live_threshold_minutes=STALE_AFTER_MIN)
    today = date.fromisoformat(s["today"])
    snap = Snapshot(
        plant_name=plant.name,
        now_local=now_local,
        has_data=bool(s["has_data"]),
        currency=plant.currency or "INR",
        capacity_kw=plant.capacity_kw,
        today_kwh=s["today_kwh"],
        today_is_partial=s["today_is_partial"],
        yesterday_kwh=s["yesterday_kwh"],
        lifetime_kwh=s["lifetime_kwh"],
        data_since=date.fromisoformat(s["data_range"]["first"]) if s["data_range"] else None,
        month_kwh=s["this_month_kwh"],
    )

    snap.sunrise, snap.sunset = _sun(plant, today, tz)
    snap.predawn = now_local < snap.sunrise
    snap.night = snap.predawn or now_local >= snap.sunset

    latest = s["latest_reading"]
    if latest is not None:
        snap.reading_age_min = latest["age_minutes"]
        snap.last_reading_at = datetime.fromisoformat(latest["ts"]).astimezone(tz)
        snap.stale = not latest["is_live"]
        if latest["is_live"] and latest["power_w"] is not None:
            snap.now_kw = latest["power_w"] / 1000
        prev_sunset = _sun(plant, today - timedelta(days=1), tz)[1]
        if snap.stale and inverter_asleep(
            snap.last_reading_at, now_local, snap.sunrise, snap.sunset, prev_sunset
        ):
            snap.stale, snap.asleep = False, True

    snap.page = page
    if page != "today" and snap.has_data and not calm(snap):
        from app.services import kindle_pages

        snap.page_data = kindle_pages.collect_page(db, plant, snap, page)
        return snap

    day = analytics.intraday(db, plant, today)
    snap.curve = _curve(day, tz)
    snap.curve_sources = day["sources"]
    if snap.curve:
        m, w = max(snap.curve, key=lambda p: p[1])
        snap.peak_w, snap.peak_at = w, f"{int(m) // 60:02d}:{int(m) % 60:02d}"
    snap.yesterday_curve = _curve(analytics.intraday(db, plant, today - timedelta(days=1)), tz)
    snap.sky = _sky(
        db, plant, today, tz, day["weather_hourly"], range(snap.sunrise.hour, snap.sunset.hour + 1)
    )
    snap.week = _week(db, plant, today, snap.today_kwh)

    target = today if snap.predawn else today + timedelta(days=1)
    snap.forecast, snap.forecast_hidden_reason = _forecast_for(db, plant, target)
    if snap.predawn:
        snap.today_forecast, snap.today_forecast_hidden_reason = snap.forecast, snap.forecast_hidden_reason
    else:
        snap.today_forecast, snap.today_forecast_hidden_reason = _forecast_for(db, plant, today)
    _set_pace(snap)

    if snap.month_kwh is not None:
        sv = analytics.savings(db, plant, today.replace(day=1), today)
        snap.month_savings = sv.get("estimated_value")
        if snap.month_savings is None and sv.get("missing_inputs"):
            snap.month_savings_note = (
                "tariff not set" if "tariff" in sv["missing_inputs"][0] else "usage not set"
            )

    overview = bills_svc.bills_overview(db, plant)
    to_date = overview["summary"].get("to_date")
    if to_date and to_date.get("total") is not None:
        snap.saved_to_date = to_date["total"]
        snap.saved_measured = to_date.get("measured")
        snap.saved_estimated = to_date.get("estimated")
    snap.bill_status = bill_status([b for b, _ in overview["bills"]], today)
    return snap


def _minute(t: datetime) -> float:
    return t.hour * 60 + t.minute + t.second / 60


def _set_pace(snap: Snapshot) -> None:
    """Expected energy by now and the pace pill. "Now" for the expectation is the time of the latest
    live reading (today's kWh is as of that sync), else the clock."""
    fc = snap.today_forecast
    if fc is None or snap.predawn or snap.sunrise is None or snap.sunset is None:
        return
    as_of = snap.now_local
    if snap.last_reading_at is not None and not snap.stale and snap.last_reading_at.date() == as_of.date():
        as_of = min(as_of, snap.last_reading_at)
    share, snap.expected_basis = expected_share(
        _minute(as_of), snap.yesterday_curve, _minute(snap.sunrise), _minute(snap.sunset)
    )
    snap.expected_by_now = fc["predicted_kwh"] * share
    snap.pace_status = pace_status(snap.today_kwh, snap.expected_by_now, _minute(snap.now_local))


# --------------------------------------------------------------------------- formatting


def fmt_kwh(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:.1f}"


def fmt_money(v: float, currency: str) -> str:
    n = round(v)
    digits = str(abs(n))
    if currency == "INR" and len(digits) > 3:  # Indian grouping: 1,23,456
        head, groups = digits[:-3], [digits[-3:]]
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join([head, *groups] if head else groups)
    elif len(digits) > 3:
        digits = f"{abs(n):,}"
    symbol = "₹" if currency == "INR" else f"{currency} "
    return ("-" if n < 0 else "") + symbol + digits


def fmt_age(minutes: int) -> str:
    if minutes < 90:
        return f"{minutes} min"
    if minutes < 48 * 60:
        h, m = divmod(minutes, 60)
        return f"{h} h {m:02d} min" if h < 10 else f"{h} h"
    return f"{minutes // 1440} days"


# --------------------------------------------------------------------------- drawing


@lru_cache(maxsize=64)
def _font(px: int, bold: bool) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_DIR / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), px)


@lru_cache(maxsize=1024)
def _ink(s: str, px: int, bold: bool) -> tuple[int, int, float]:
    """(first inked x, last inked x + 1, advance) of ``s`` drawn from x=0 on the baseline.

    Glyphs have side bearings (a 240 px "9" starts ~12 px right of its origin), so text placed
    by its layout box looks indented. Aligning the ink makes every row start on the same margin.
    """
    font = _font(px, bold)
    advance = font.getlength(s)
    pad = px
    img = Image.new("L", (int(advance) + 2 * pad, 3 * px), 0)
    ImageDraw.Draw(img).text((pad, 2 * px), s, font=font, anchor="ls", fill=255)
    box = img.getbbox()
    if box is None:
        return 0, int(advance), advance
    return box[0] - pad, box[2] - pad, advance


def dash_runs(pts: list[tuple[float, float]], dash: float, gap: float) -> list[list[tuple[float, float]]]:
    """The inked pieces of a dashed polyline. The dash/gap phase carries over from one segment to
    the next, so a dense curve (a point every 5 min) still shows an even dash pattern."""
    if len(pts) < 2:
        return []
    runs: list[list[tuple[float, float]]] = []
    cur = [pts[0]]
    on, left = True, dash
    for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
        seg = math.hypot(x1 - x0, y1 - y0)
        pos = 0.0
        while seg - pos > 1e-9:
            step = min(left, seg - pos)
            pos += step
            left -= step
            p = (x0 + (x1 - x0) * pos / seg, y0 + (y1 - y0) * pos / seg)
            if on:
                cur.append(p)
            if left <= 1e-9:
                if on:
                    runs.append(cur)
                cur = [p]
                on = not on
                left = dash if on else gap
    if on and len(cur) >= 2:
        runs.append(cur)
    return runs


class Canvas:
    """Draws in 1072x1448 design units, scaled to the requested size."""

    def __init__(self, width: int, height: int):
        self.img = Image.new("L", (width, height), WHITE)
        self.d = ImageDraw.Draw(self.img)
        self.sx, self.sy = width / BASE_W, height / BASE_H
        self.sf = min(self.sx, self.sy)

    def font(self, size: float, bold: bool = False) -> ImageFont.FreeTypeFont:
        return _font(max(8, round(size * self.sf)), bold)

    def width(self, s: str, size: float, bold: bool = False) -> float:
        return self.d.textlength(s, font=self.font(size, bold)) / self.sx

    def fit(self, s: str, size: float, bold: bool, max_w: float) -> float:
        while size > 12 and self.width(s, size, bold) > max_w:
            size *= 0.95
        return size

    def ellipsize(self, s: str, size: float, bold: bool, max_w: float) -> str:
        if self.width(s, size, bold) <= max_w:
            return s
        while s and self.width(s + "…", size, bold) > max_w:
            s = s[:-1]
        return s.rstrip() + "…"

    def text(
        self, x: float, y: float, s: str, size: float, bold: bool = False, anchor: str = "ls", fill=BLACK
    ):
        font = self.font(size, bold)
        px = x * self.sx
        if s.strip() and anchor[0] in "lr":  # put the visible ink exactly on the margin
            left, right, advance = _ink(s, font.size, bold)
            px += -left if anchor[0] == "l" else advance - right
        self.d.text((px, y * self.sy), s, font=font, anchor=anchor, fill=fill)

    def rect(self, x0: float, y0: float, x1: float, y1: float, fill=None, outline=None, width: float = 0):
        self.d.rectangle(
            (x0 * self.sx, y0 * self.sy, x1 * self.sx, y1 * self.sy),
            fill=fill,
            outline=outline,
            width=max(1, round(width * self.sf)) if outline is not None else 0,
        )

    def circle(self, x: float, y: float, r: float, fill=None, outline=None, width: float = 0):
        self.d.ellipse(
            ((x - r) * self.sx, (y - r) * self.sy, (x + r) * self.sx, (y + r) * self.sy),
            fill=fill,
            outline=outline,
            width=max(1, round(width * self.sf)) if outline is not None else 0,
        )

    def dashed(self, pts: list[tuple[float, float]], dash: float, gap: float, width: float, fill=BLACK):
        """Dashed polyline through design-unit points; the pattern runs on across the vertices."""
        px = [(x * self.sx, y * self.sy) for x, y in pts]
        for run in dash_runs(px, dash * self.sf, gap * self.sf):
            self.d.line(run, fill=fill, width=max(1, round(width * self.sf)), joint="curve")

    def hline(self, y: float, x0: float = 48, x1: float = BASE_W - 48, width: float = 4, fill=BLACK):
        self.rect(x0, y - width / 2, x1, y + width / 2, fill=fill)

    def pill(self, x: float, y: float, s: str, size: float, anchor_right: bool = False):
        """White-on-black label (baseline at y): used for warnings that must not be missed."""
        w = self.width(s, size, True)
        pad = size * 0.35
        x0 = x - w - 2 * pad if anchor_right else x
        self.rect(x0, y - size * 0.95, x0 + w + 2 * pad, y + size * 0.3, fill=BLACK)
        self.text(x0 + pad, y, s, size, True, fill=WHITE)


M = 48  # side margin (design units)
R = BASE_W - M


def _header(c: Canvas, snap: Snapshot) -> float:
    upd = f"{'Data from' if snap.offline else 'Updated'} {snap.now_local:%H:%M %Z}"
    c.text(R, 92, upd, 40, anchor="rs")
    name_w = R - M - c.width(upd, 40) - 32
    c.text(M, 92, snap.plant_name, c.fit(snap.plant_name, 56, True, name_w), True)
    day = _date_label(snap.now_local)
    c.text(R, 156, day, 36, anchor="rs")
    avail = R - M - c.width(day, 36) - 28  # the status line must never run into the date

    def status(text: str, bold: bool = False):
        c.text(M, 156, text, c.fit(text, 36, bold, avail), bold)

    # Problems are said in plain words (no alarm styling); the calm screen is shown instead.
    if snap.offline:
        status("Not connected · showing the last data", True)
    elif snap.reading_age_min is None:
        if snap.has_data:
            status("No live readings", True)
    elif snap.asleep and snap.last_reading_at is not None:
        status(f"Inverter asleep since {snap.last_reading_at:%H:%M}")
    elif snap.stale and snap.last_reading_at is not None:
        status(f"No live data since {_when(snap.last_reading_at, snap.now_local)}", True)
    else:
        status(f"Live · reading {fmt_age(snap.reading_age_min)} ago")
    c.hline(190, width=5)
    return 190


def _date_label(t: datetime) -> str:
    return f"{t:%a} {t.day} {t:%b}"


def _footer(c: Canvas, snap: Snapshot, battery: int | None, refresh: str):
    """Battery (when the Kindle sends X-Battery) and the next refresh (big in the calm screen instead).

    The offline copy has neither: it is shown later, when both would be out of date.
    """
    y = 1428
    c.hline(1382, width=3)
    if snap.offline:
        return
    if battery is not None:
        if battery <= 15:
            c.pill(M, y, f"Kindle battery {battery}% · charge it", 32)
        else:
            c.text(M, y, f"Kindle battery {battery}%", 32)
    if not (snap.has_data and calm(snap)):
        c.text(R, y, f"Next refresh {refresh}", 32, True, anchor="rs")


def _page_footer(c: Canvas, snap: Snapshot, battery: int | None, refresh: str):
    """Paged screens: battery left, one dot per page (current filled) centred, next refresh right,
    and faint arrows at the middle of the left/right edges (the tap zones for previous / next)."""
    y = 1428
    c.hline(1382, width=3)
    if battery is not None:
        if battery <= 15:
            c.pill(M, y, f"Battery {battery}% · charge it", 32)
        else:
            c.text(M, y, f"Battery {battery}%", 32)
    current = PAGES.index(snap.page) if snap.page in PAGES else 0
    for i in range(len(PAGES)):
        x = BASE_W / 2 + (i - (len(PAGES) - 1) / 2) * 44
        if i == current:
            c.circle(x, y - 10, 10, fill=BLACK)
        else:
            c.circle(x, y - 10, 9, fill=WHITE, outline=BLACK, width=3)
    c.text(R, y, f"Next {refresh}", 32, True, anchor="rs")
    for x0, x1 in ((26, 12), (BASE_W - 26, BASE_W - 12)):
        pts = [(x0 * c.sx, 756 * c.sy), (x1 * c.sx, 770 * c.sy), (x0 * c.sx, 784 * c.sy)]
        c.d.line(pts, fill=MID, width=max(2, round(5 * c.sf)), joint="curve")


@dataclass
class _ChartX:
    left: float
    right: float
    x_min: int  # local minute of day
    x_max: int

    def px(self, m: float) -> float:
        return self.left + (m - self.x_min) / (self.x_max - self.x_min) * (self.right - self.left)


def _chart_x(snap: Snapshot) -> _ChartX:
    rise = _minute(snap.sunrise) if snap.sunrise else 360
    sett = _minute(snap.sunset) if snap.sunset else 1110
    x_min = min(math.floor(rise / 60), 6) * 60
    x_max = max(math.ceil(sett / 60), 19) * 60
    if snap.curve:
        x_min = min(x_min, math.floor(snap.curve[0][0] / 60) * 60)
        x_max = max(x_max, math.ceil(snap.curve[-1][0] / 60) * 60)
    return _ChartX(M + 64, R - 8, x_min, x_max)


def _chart(c: Canvas, snap: Snapshot, top: float, bottom: float):
    """Today's power (grey fill + thick line) over yesterday's (dashed), y-axis scaled to the peaks."""
    cx = _chart_x(snap)
    left, right = cx.left, cx.right
    yesterday = [(m, w) for m, w in snap.yesterday_curve if cx.x_min <= m <= cx.x_max]
    y_peak = max((w for _, w in yesterday), default=None)
    y_max_kw = chart_y_max_kw(snap.peak_w, y_peak)

    def py(w: float) -> float:
        return bottom - (w / 1000) / y_max_kw * (bottom - top)

    for i in range(1, round(y_max_kw / 0.5) + 1):
        y = py(i * 500)
        c.hline(y, left, right, width=2, fill=FAINT)
        c.text(left - 14, y + 10, f"{i * 0.5:g}", 28, anchor="rs")
    c.text(left - 14, bottom + 10, "0", 28, anchor="rs")
    c.text(left - 14, top - 20, "kW", 26, anchor="rs")
    for h in range(cx.x_min // 60, cx.x_max // 60 + 1):
        if h % 3 == 0:
            x = cx.px(h * 60)
            c.rect(x - 1.5, bottom, x + 1.5, bottom + 12, fill=BLACK)
            c.text(x, bottom + 42, f"{h:02d}:00", 28, anchor="ms")

    # yesterday first (underneath), then today; never across a gap in the data (> GAP_MIN)
    for seg in curve_segments(yesterday):
        if len(seg) >= 2:
            c.dashed([(cx.px(m), py(w)) for m, w in seg], dash=14, gap=9, width=3.5)
    base = bottom * c.sy
    for seg in curve_segments(snap.curve):
        pts = [(cx.px(m) * c.sx, py(w) * c.sy) for m, w in seg]
        if len(pts) >= 2:
            c.d.polygon([(pts[0][0], base), *pts, (pts[-1][0], base)], fill=LIGHT)
            c.d.line(pts, fill=BLACK, width=max(2, round(6 * c.sf)), joint="curve")
        else:
            x, y = pts[0]
            r = 5 * c.sf
            c.d.ellipse((x - r, y - r, x + r, y + r), fill=BLACK)
    c.hline(bottom, left, right, width=4)
    if not snap.curve:
        c.text((left + right) / 2, (top + bottom) / 2 + 14, "No power readings today yet", 40, anchor="ms")
    if yesterday:  # legend, top left inside the chart (the y-axis headroom keeps it clear of the curves)
        x, y = left + 22, top + 34
        c.rect(x - 10, y - 24, _legend_end(c, x), y + 5, fill=WHITE)
        c.rect(x, y - 11, x + 50, y - 6, fill=BLACK)
        c.text(x + 64, y, "today", 28)
        x2 = x + 64 + c.width("today", 28) + 40
        c.dashed([(x2, y - 8.5), (x2 + 50, y - 8.5)], dash=14, gap=9, width=3.5)
        c.text(x2 + 64, y, "yesterday", 28)


def _legend_end(c: Canvas, x: float) -> float:
    """Right end of the chart legend (backing box) starting at ``x``."""
    return x + 64 + c.width("today", 28) + 40 + 64 + c.width("yesterday", 28) + 10


def _sun_glyph(c: Canvas, x: float, y: float, r: float, filled: bool):
    for k in range(8):
        a = k * math.pi / 4
        c.d.line(
            [
                ((x + math.cos(a) * (r + 4)) * c.sx, (y + math.sin(a) * (r + 4)) * c.sy),
                ((x + math.cos(a) * (r + 10)) * c.sx, (y + math.sin(a) * (r + 10)) * c.sy),
            ],
            fill=BLACK,
            width=max(1, round(3 * c.sf)),
        )
    c.circle(x, y, r, fill=BLACK if filled else WHITE, outline=BLACK, width=3)


def _cloud_glyph(c: Canvas, x: float, y: float, fill: int):
    """Three bumps on a flat base, outlined: drawn black 3 units larger, then filled inside."""
    bumps = [(-12, 2, 10), (1, -5, 13), (13, 3, 9)]
    for grow, colour in ((3, BLACK), (0, fill)):
        for dx, dy, r in bumps:
            c.circle(x + dx, y + dy, r + grow, fill=colour)
        c.rect(x - 12, y + 2, x + 13, y + 12 + grow, fill=colour)


def sky_glyph(c: Canvas, x: float, y: float, kind: str):
    if kind in ("sun", "sun_outline"):
        _sun_glyph(c, x, y, 11, filled=kind == "sun")
    elif kind == "partly":
        _sun_glyph(c, x - 10, y - 9, 7, filled=False)
        _cloud_glyph(c, x + 6, y + 6, WHITE)
    else:
        _cloud_glyph(c, x, y, LIGHT)


def _sky_strip(c: Canvas, snap: Snapshot, y: float):
    """One icon per daylight hour (cloud cover), centred on its hour of the chart above."""
    cx = _chart_x(snap)
    c.text(M, y + 10, "Sky", 28, True)
    for hour, cloud in snap.sky:
        m = hour * 60 + 30
        if cx.x_min <= m <= cx.x_max:
            sky_glyph(c, cx.px(m), y, sky_icon(cloud))


def _week_strip(c: Canvas, snap: Snapshot, title_y: float, bars_top: float, base: float, label_y: float):
    """The 7 previous days as black bars and today as a grey bar inside a dashed outline that
    reaches today's forecast. Missing days keep their slot, marked "—"."""
    if not snap.week:  # nothing collected (e.g. a hand-made snapshot): leave the strip out
        return
    c.text(M, title_y, "LAST 7 DAYS", 34, True)
    avg = week_average(snap.week)
    if avg is not None:
        c.text(R, title_y, f"avg {fmt_kwh(avg)} kWh/day", 30, anchor="rs")
    fc = snap.today_forecast["predicted_kwh"] if snap.today_forecast else None
    scale = max([v for _, v in snap.week if v is not None] + ([fc] if fc else []) + [0.1])
    n = len(snap.week)
    slot = (R - M) / n
    bar_w = slot * 0.76

    def bar_y(v: float) -> float:
        return base - (base - bars_top) * min(v, scale) / scale

    for i, (d, v) in enumerate(snap.week):
        mid = M + slot * (i + 0.5)
        x0, x1 = mid - bar_w / 2, mid + bar_w / 2
        is_today = i == n - 1
        if is_today and fc:
            y = bar_y(fc)
            c.dashed([(x0, base), (x0, y), (x1, y), (x1, base)], dash=10, gap=7, width=2.5, fill=MID)
        if v is not None:
            y = bar_y(v)
            if is_today:
                c.rect(x0, y, x1, base, fill=LIGHT, outline=BLACK, width=3)
            else:
                c.rect(x0, y, x1, base, fill=BLACK)
            c.text(mid, y - 10, fmt_kwh(v), 26, True, anchor="ms")
        elif not is_today:  # today without a value yet: just the forecast outline
            c.text(mid, base - 14, "—", 30, True, anchor="ms")
        c.text(mid, label_y, "Today" if is_today else f"{d:%a}"[:2], 28, anchor="ms")
    c.hline(base, width=3)


def _progress(c: Canvas, snap: Snapshot, top: float, bottom: float, label_y: float):
    """Today's kWh against today's forecast, with a tick at the energy expected by now."""
    fc = snap.today_forecast["predicted_kwh"]
    span = R - M

    def x_at(v: float) -> float:
        return M + span * max(0.0, min(1.0, v / fc)) if fc > 0 else M

    c.rect(M, top, R, bottom, outline=BLACK, width=3)
    if snap.today_kwh:
        c.rect(M, top, x_at(snap.today_kwh), bottom, fill=BLACK)
    if snap.expected_by_now is not None:
        x = x_at(snap.expected_by_now)
        c.rect(x - 3, top - 13, x + 3, bottom + 13, fill=BLACK)  # sticks out: visible on the fill too
    c.text(M, label_y, "0", 26)
    c.text(R, label_y, f"{fmt_kwh(fc)} kWh", 26, anchor="rs")


def _value_unit(
    c: Canvas, x: float, y: float, value: str, size: float, unit: str, unit_size: float, missing: str = "—"
) -> float:
    """Bold value followed by a lighter unit on the same baseline; returns the right edge.

    A missing value ("—") is drawn as the short ``missing`` phrase, not as a huge dash.
    """
    if value == "—":
        small = min(size, 64 if missing != "—" else 96)
        if size > 120:  # big hero slot: centre the phrase in it
            y -= (size - small) * 0.45
        c.text(x, y, missing, small, True)
        return x + c.width(missing, small, True)
    c.text(x, y, value, size, True)
    x += c.width(value, size, True)
    if unit and value != "—":
        x += size * 0.12
        c.text(x, y, unit, unit_size)
        x += c.width(unit, unit_size)
    return x


def _forecast_line(snap: Snapshot) -> tuple[str, str]:
    fc = snap.forecast
    if fc is None:
        return "—", f"Hidden: {snap.forecast_hidden_reason}" if snap.forecast_hidden_reason else ""
    rng = ""
    if fc["lower_kwh"] is not None and fc["upper_kwh"] is not None:
        rng = f"likely {fmt_kwh(fc['lower_kwh'])}–{fmt_kwh(fc['upper_kwh'])} kWh"
    if fc["weather_input_kind"] != "forecast":
        rng = (rng + " · " if rng else "") + "made without a weather forecast"
    return fmt_kwh(fc["predicted_kwh"]), rng


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _savings_value(snap: Snapshot) -> str:
    return fmt_money(snap.month_savings, snap.currency) if snap.month_savings is not None else "—"


def _today_block(c: Canvas, snap: Snapshot):
    """Today's kWh (hero, left), today's forecast and the pace (right), the progress bar below."""
    c.text(M, 250, "TODAY SO FAR" if snap.today_is_partial else "TODAY", 36, True)
    value = fmt_kwh(snap.today_kwh) if snap.today_kwh is not None else "—"
    hero_right = _value_unit(c, M, 414, value, 170, "kWh", 64, missing="No data yet")
    avail = R - hero_right - 36

    def right(y: float, s: str, size: float):
        c.text(R, y, s, c.fit(s, size, False, avail), anchor="rs")

    fc = snap.today_forecast
    if fc is None:
        if snap.today_forecast_hidden_reason:
            right(300, f"Forecast hidden: {snap.today_forecast_hidden_reason}", 30)
        else:
            right(300, "No forecast for today", 30)
        return
    right(298, f"Forecast today ~{fmt_kwh(fc['predicted_kwh'])} kWh", 34)
    if snap.pace_status and snap.expected_by_now is not None:
        c.pill(R, 372, snap.pace_status, 40, anchor_right=True)
        right(420, f"expected ~{fmt_kwh(snap.expected_by_now)} by now", 30)
    _progress(c, snap, 444, 478, 520)


def _bottom_row(c: Canvas, snap: Snapshot, y: float):
    """Tomorrow's forecast (left) and this month + savings (right), one line."""
    c.text(M, y, "Tomorrow", 32, True)
    x = M + c.width("Tomorrow", 32, True) + 18
    fc = snap.forecast
    if fc is not None:
        x = _value_unit(c, x, y, fmt_kwh(fc["predicted_kwh"]), 50, "kWh", 30)
    else:
        s = "forecast hidden" if snap.forecast_hidden_reason else "no forecast yet"
        c.text(x, y, s, 30)
        x += c.width(s, 30)
    month = fmt_kwh(snap.month_kwh) if snap.month_kwh is not None else "—"
    line = f"Month {month} kWh"
    if snap.saved_to_date is not None:
        line += f" · saved so far {fmt_money(snap.saved_to_date, snap.currency)}"
    elif snap.month_savings is not None:
        line += f" · saved ~{_savings_value(snap)}"
    elif snap.month_savings_note:
        line += f" · {snap.month_savings_note}"
    avail = R - x - 36
    size = max(26.0, c.fit(line, 32, False, avail))
    c.text(R, y, c.ellipsize(line, size, False, avail), size, anchor="rs")


def _draw_day(c: Canvas, snap: Snapshot):
    _header(c, snap)
    _today_block(c, snap)

    # now + peak
    c.text(M, 592, "NOW", 36, True)
    x = M + c.width("NOW", 36, True) + 20
    if snap.now_kw is not None:
        _value_unit(c, x, 592, f"{snap.now_kw:.2f}", 72, "kW", 40)
    else:
        c.text(x, 592, "Inverter asleep" if snap.asleep else "No live reading", 36)
    if snap.peak_w is not None:
        c.text(R, 592, f"Peak {snap.peak_w / 1000:.2f} kW at {snap.peak_at}", 32, anchor="rs")
    c.hline(622, width=3)

    # chart; the sky strip under it when there is weather data, else the chart takes its room
    if snap.sky:
        _chart(c, snap, 676, 900)
        _sky_strip(c, snap, 994)
    else:
        _chart(c, snap, 676, 950)

    c.hline(1040, width=3)
    _week_strip(c, snap, 1090, 1136, 1252, 1290)
    c.hline(1306, width=3)
    _bottom_row(c, snap, 1360)


def _draw_night(c: Canvas, snap: Snapshot, refresh: str):
    """The calm screen, no chart (see ``calm``): two big rows, the day's generation and the total
    generated so far, then the forecast, the last 7 days and what comes next.
    """
    _header(c, snap)
    if snap.predawn:
        label, value, partial, fc_label = "GENERATED YESTERDAY", snap.yesterday_kwh, False, "Today's forecast"
    else:
        value, partial = snap.today_kwh, snap.today_is_partial
        label = "GENERATED TODAY" if snap.night else "GENERATED TODAY SO FAR"
        fc_label = "Tomorrow's forecast"
    c.text(M, 254, label, 40, True)
    missing = "No data for yesterday" if snap.predawn else "No data for today"
    _value_unit(c, M, 420, fmt_kwh(value) if value is not None else "—", 170, "kWh", 70, missing=missing)
    if partial and snap.stale and snap.night:
        c.text(R, 254, "Final value not synced yet", 32, anchor="rs")

    c.hline(470, width=3)
    since = f"Since {snap.data_since.day} {snap.data_since:%b %Y}" if snap.data_since else ""
    c.text(M, 534, "TOTAL GENERATED", 40, True)
    if since:
        c.text(R, 534, since, 34, anchor="rs")
    total = fmt_kwh(snap.lifetime_kwh) if snap.lifetime_kwh is not None else "—"
    _value_unit(c, M, 700, total, 170, "kWh", 70)
    c.hline(748, width=3)

    c.text(M, 818, fc_label, 38, True)
    val, rng = _forecast_line(snap)
    _value_unit(c, M + c.width(fc_label, 38, True) + 26, 818, val, 72, "kWh", 40, missing="None yet")
    if rng:
        c.text(M, 866, _cap(rng), 32)

    c.hline(900, width=3)
    _week_strip(c, snap, 950, 994, 1102, 1138)

    month = fmt_kwh(snap.month_kwh) if snap.month_kwh is not None else "—"
    line = f"This month {month} kWh"
    if snap.saved_to_date is not None:
        line += f" · saved so far {fmt_money(snap.saved_to_date, snap.currency)}"
    elif snap.month_savings is not None:
        line += f" · saved {_savings_value(snap)} (est.)"
    elif snap.month_savings_note:
        line += f" · savings: {snap.month_savings_note}"
    c.text(M, 1204, c.ellipsize(line, 36, False, R - M), 36)

    # electricity bill: a reminder when the month's bill is missing, a tick when it is in
    if snap.bill_status and not snap.offline:
        kind, text = snap.bill_status
        if kind == "ok":
            c.text(M, 1268, f"✓ {text}", 34)
        else:
            c.pill(M, 1268, f"Reminder: {text}" if kind == "due" else text, 34)

    if not snap.offline and _refresh_is_far(snap.now_local, refresh):
        c.text(BASE_W / 2, 1346, f"Next update {refresh}", 50, True, anchor="ms")


def _draw_empty(c: Canvas, snap: Snapshot):
    _header(c, snap)
    c.text(BASE_W / 2, 700, "No data yet", 120, True, anchor="ms")
    c.text(BASE_W / 2, 790, "Connect SEMS or import data", 44, anchor="ms")
    c.text(BASE_W / 2, 850, "in the web app.", 44, anchor="ms")


def draw(
    snap: Snapshot,
    width: int = BASE_W,
    height: int = BASE_H,
    *,
    battery: int | None = None,
    refresh: str | None = None,
) -> Image.Image:
    c = Canvas(width, height)
    refresh = refresh or next_refresh(snap.now_local)
    if not snap.has_data:
        _draw_empty(c, snap)
    elif calm(snap):
        _draw_night(c, snap, refresh)
    else:
        if snap.page == "today" or snap.page_data is None:
            _draw_day(c, snap)
        else:
            from app.services import kindle_pages

            _header(c, snap)
            kindle_pages.draw_page(c, snap)
        _page_footer(c, snap, battery, refresh)
        return c.img
    _footer(c, snap, battery, refresh)
    return c.img


def screen_kind(snap: Snapshot) -> str:
    """ "pages" when the four touch pages apply, else "calm" (night, no live data, offline copy or
    no data at all: one screen only, so the Kindle ignores touches)."""
    return "pages" if snap.has_data and not calm(snap) else "calm"


def to_png(img: Image.Image, rotate: int = 0) -> bytes:
    """Rotate (degrees clockwise), snap to the 16 e-ink grey levels, encode as 8-bit grey PNG."""
    turn = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    if rotate in turn:
        img = img.transpose(turn[rotate])
    img = img.point(lambda v: (v + 8) // 17 * 17)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_dashboard(
    db: Session,
    plant: Plant,
    *,
    width: int = BASE_W,
    height: int = BASE_H,
    rotate: int = 0,
    battery: int | None = None,
    refresh: str | None = None,
    now: datetime | None = None,
    layout: str = "auto",
    page: str = "today",
) -> tuple[bytes, str]:
    """The PNG and the screen kind (see ``screen_kind``). ``layout="offline"``: the calm screen
    marked as an offline copy, which the Kindle keeps and shows when it cannot reach the server
    (always the Today data; it has no pages)."""
    offline = layout == "offline"
    snap = collect(db, plant, now, "today" if offline else page)
    snap.offline = offline
    return to_png(draw(snap, width, height, battery=battery, refresh=refresh), rotate), screen_kind(snap)


# --------------------------------------------------------------------------- cache


class PngCache:
    """Tiny in-process TTL cache (Render free has 512 MB; a dashboard PNG is ~40 KB, 4 pages each)."""

    def __init__(self, ttl_seconds: float = 300, max_entries: int = 32):
        self.ttl, self.max = ttl_seconds, max_entries
        self._items: dict[tuple, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple) -> Any:
        with self._lock:
            hit = self._items.get(key)
            if hit is None or time.monotonic() - hit[0] > self.ttl:
                self._items.pop(key, None)
                return None
            return hit[1]

    def put(self, key: tuple, png: Any) -> None:
        with self._lock:
            now = time.monotonic()
            for k in [k for k, (t, _) in self._items.items() if now - t > self.ttl]:
                del self._items[k]
            while len(self._items) >= self.max:
                del self._items[min(self._items, key=lambda k: self._items[k][0])]
            self._items[key] = (now, png)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


png_cache = PngCache()
