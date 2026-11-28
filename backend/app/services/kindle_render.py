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

from app.db.models import DataSource, Forecast, ModelVersion, Plant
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


def collect(db: Session, plant: Plant, now: datetime | None = None) -> Snapshot:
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

    day = analytics.intraday(db, plant, today)
    for r in day["readings"]:
        if r["power_w"] is None:
            continue
        t = datetime.fromisoformat(r["ts"]).astimezone(tz)
        snap.curve.append((t.hour * 60 + t.minute + t.second / 60, float(r["power_w"])))
    snap.curve_sources = day["sources"]
    if snap.curve:
        m, w = max(snap.curve, key=lambda p: p[1])
        snap.peak_w, snap.peak_at = w, f"{int(m) // 60:02d}:{int(m) % 60:02d}"

    target = today if snap.predawn else today + timedelta(days=1)
    snap.forecast, snap.forecast_hidden_reason = _forecast_for(db, plant, target)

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


def _chart(c: Canvas, snap: Snapshot, top: float, bottom: float):
    left, right = M + 64, R - 8
    rise = snap.sunrise.hour * 60 + snap.sunrise.minute if snap.sunrise else 360
    sett = snap.sunset.hour * 60 + snap.sunset.minute if snap.sunset else 1110
    x_min = min(math.floor(rise / 60), 6) * 60
    x_max = max(math.ceil(sett / 60), 19) * 60
    if snap.curve:
        x_min = min(x_min, math.floor(snap.curve[0][0] / 60) * 60)
        x_max = max(x_max, math.ceil(snap.curve[-1][0] / 60) * 60)
    peak = max((w for _, w in snap.curve), default=0.0)
    y_max_kw = max(math.ceil(max(peak / 1000, snap.capacity_kw or 0, 1)), 1)

    def px(m: float) -> float:
        return left + (m - x_min) / (x_max - x_min) * (right - left)

    def py(w: float) -> float:
        return bottom - (w / 1000) / y_max_kw * (bottom - top)

    step = 1 if y_max_kw <= 6 else 2
    for k in range(step, y_max_kw + 1, step):
        y = py(k * 1000)
        c.hline(y, left, right, width=2, fill=FAINT)
        c.text(left - 14, y + 11, f"{k}", 30, anchor="rs")
    c.text(left - 14, bottom + 11, "0", 30, anchor="rs")
    c.text(left - 14, top - 18, "kW", 28, anchor="rs")
    for h in range(x_min // 60, x_max // 60 + 1):
        if h % 3 == 0:
            x = px(h * 60)
            c.rect(x - 1.5, bottom, x + 1.5, bottom + 12, fill=BLACK)
            c.text(x, bottom + 44, f"{h:02d}:00", 30, anchor="ms")

    # never draw across a gap in the data (> 15 min without readings): missing data stays visible
    segments: list[list[tuple[float, float]]] = []
    last_m: float | None = None
    for m, w in snap.curve:
        if last_m is None or m - last_m > 15:
            segments.append([])
        segments[-1].append((px(m) * c.sx, py(w) * c.sy))
        last_m = m
    base = bottom * c.sy
    for pts in segments:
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


def _saved_split(snap: Snapshot) -> str:
    parts = []
    if snap.saved_measured is not None:
        parts.append(f"{fmt_money(snap.saved_measured, snap.currency)} from bills")
    if snap.saved_estimated:
        parts.append(f"{fmt_money(snap.saved_estimated, snap.currency)} est.")
    return " · ".join(parts)


def _savings_value(snap: Snapshot) -> str:
    return fmt_money(snap.month_savings, snap.currency) if snap.month_savings is not None else "—"


def _draw_day(c: Canvas, snap: Snapshot):
    _header(c, snap)
    # hero: today's energy, readable across the room
    c.text(M, 250, "TODAY SO FAR" if snap.today_is_partial else "TODAY", 40, True)
    value = fmt_kwh(snap.today_kwh) if snap.today_kwh is not None else "—"
    _value_unit(c, M, 462, value, 240, "kWh", 84, missing="No data for today yet")

    # now + peak
    c.text(M, 548, "NOW", 40, True)
    x = M + c.width("NOW", 40, True) + 22
    if snap.now_kw is not None:
        _value_unit(c, x, 548, f"{snap.now_kw:.2f}", 84, "kW", 46)
    else:
        c.text(x, 548, "Inverter asleep" if snap.asleep else "No live reading", 40)
    if snap.peak_w is not None:
        c.text(R, 548, f"Peak {snap.peak_w / 1000:.2f} kW at {snap.peak_at}", 34, anchor="rs")
    c.hline(584, width=3)

    _chart(c, snap, 640, 930)

    # tomorrow's forecast
    c.hline(1010, width=3)
    val, rng = _forecast_line(snap)
    c.text(M, 1092, "Tomorrow", 50, True)
    _value_unit(
        c, M + c.width("Tomorrow", 50, True) + 28, 1092, val, 80, "kWh", 44, missing="No forecast yet"
    )
    if val != "—":
        rng = "Forecast · " + rng if rng else "Forecast"
    if rng:
        c.text(M, 1144, _cap(rng), 34)

    # this month + savings (from the bills when there are any)
    c.hline(1176, width=3)
    c.text(M, 1226, "THIS MONTH", 34, True)
    month = fmt_kwh(snap.month_kwh) if snap.month_kwh is not None else "—"
    _value_unit(c, M, 1318, month, 80, "kWh", 44)
    if snap.saved_to_date is not None:
        c.text(560, 1226, "SAVED SO FAR", 34, True)
        sv = fmt_money(snap.saved_to_date, snap.currency)
        c.text(560, 1318, sv, c.fit(sv, 80, True, R - 560), True)
        c.text(560, 1362, c.ellipsize(_saved_split(snap), 28, False, R - 560), 28)
    else:
        c.text(560, 1226, "SAVED (ESTIMATE)", 34, True)
        sv = _savings_value(snap)
        c.text(560, 1318, sv, c.fit(sv, 80, True, R - 560), True)
        if snap.month_savings_note:
            c.text(560 + c.width(sv, 80, True) + 24, 1318, f"({snap.month_savings_note})", 32)


def _draw_night(c: Canvas, snap: Snapshot, refresh: str):
    """The calm screen, no chart (see ``calm``): two big rows, the day's generation and the total
    generated so far, then the forecast and what comes next.
    """
    _header(c, snap)
    if snap.predawn:
        label, value, partial, fc_label = "GENERATED YESTERDAY", snap.yesterday_kwh, False, "Today's forecast"
    else:
        value, partial = snap.today_kwh, snap.today_is_partial
        label = "GENERATED TODAY" if snap.night else "GENERATED TODAY SO FAR"
        fc_label = "Tomorrow's forecast"
    c.text(M, 270, label, 44, True)
    missing = "No data for yesterday" if snap.predawn else "No data for today"
    _value_unit(c, M, 470, fmt_kwh(value) if value is not None else "—", 210, "kWh", 80, missing=missing)
    if partial and snap.stale and snap.night:
        c.text(R, 270, "Final value not synced yet", 34, anchor="rs")

    c.hline(530, width=3)
    since = f"Since {snap.data_since.day} {snap.data_since:%b %Y}" if snap.data_since else ""
    c.text(M, 600, "TOTAL GENERATED", 44, True)
    if since:
        c.text(R, 600, since, 36, anchor="rs")
    total = fmt_kwh(snap.lifetime_kwh) if snap.lifetime_kwh is not None else "—"
    _value_unit(c, M, 800, total, 210, "kWh", 80)
    c.hline(860, width=3)

    c.text(M, 930, fc_label, 40, True)
    val, rng = _forecast_line(snap)
    _value_unit(c, M + c.width(fc_label, 40, True) + 28, 930, val, 80, "kWh", 44, missing="None yet")
    if rng:
        c.text(M, 984, _cap(rng), 36)

    month = fmt_kwh(snap.month_kwh) if snap.month_kwh is not None else "—"
    line = f"This month {month} kWh"
    if snap.saved_to_date is not None:
        line += f" · saved so far {fmt_money(snap.saved_to_date, snap.currency)}"
    elif snap.month_savings is not None:
        line += f" · saved {_savings_value(snap)} (est.)"
    elif snap.month_savings_note:
        line += f" · savings: {snap.month_savings_note}"
    c.text(M, 1090, c.ellipsize(line, 40, False, R - M), 40)

    # electricity bill: a reminder when the month's bill is missing, a tick when it is in
    if snap.bill_status and not snap.offline:
        kind, text = snap.bill_status
        if kind == "ok":
            c.text(M, 1180, f"✓ {text}", 38)
        else:
            c.pill(M, 1180, f"Reminder: {text}" if kind == "due" else text, 36)

    if not snap.offline and _refresh_is_far(snap.now_local, refresh):
        c.text(BASE_W / 2, 1300, f"Next update {refresh}", 56, True, anchor="ms")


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
        _draw_day(c, snap)
    _footer(c, snap, battery, refresh)
    return c.img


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
) -> bytes:
    """``layout="offline"``: the calm screen marked as an offline copy, which the Kindle keeps and
    shows when it cannot reach the server."""
    snap = collect(db, plant, now)
    snap.offline = layout == "offline"
    return to_png(draw(snap, width, height, battery=battery, refresh=refresh), rotate)


# --------------------------------------------------------------------------- cache


class PngCache:
    """Tiny in-process TTL cache (Render free has 512 MB; a dashboard PNG is ~40 KB)."""

    def __init__(self, ttl_seconds: float = 300, max_entries: int = 32):
        self.ttl, self.max = ttl_seconds, max_entries
        self._items: dict[tuple, tuple[float, bytes]] = {}
        self._lock = threading.Lock()

    def get(self, key: tuple) -> bytes | None:
        with self._lock:
            hit = self._items.get(key)
            if hit is None or time.monotonic() - hit[0] > self.ttl:
                self._items.pop(key, None)
                return None
            return hit[1]

    def put(self, key: tuple, png: bytes) -> None:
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
