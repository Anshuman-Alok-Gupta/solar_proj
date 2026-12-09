"""Kindle touch pages besides Today: Week, Savings and Health (see ``kindle_render``).

Each page is collected only when the Kindle asks for it (``collect(page=...)``), from the same
services as the rest of the app: ``analytics`` (real, non-synthetic rows only), the bills
overview for money (no new money maths here) and the sync logs / model registry for health.
Estimates are always labelled as estimates; missing data leaves its section out.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import (
    Anomaly,
    AnomalyStatus,
    ModelVersion,
    PanelCleaning,
    Plant,
    SyncLog,
    SyncStatus,
)
from app.ml.provenance import trained_on_synthetic
from app.services import analytics
from app.services import bills as bills_svc
from app.services import kindle_render as kr

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WINDOW_DAYS = 30
# Health: a day is "clear-ish" when its tilted-plane irradiance is near the best of the days
# around it and not far below the best days of the window (cloudy days are left out).
CLEAR_OF_NEIGHBOURS = 0.8
CLEAR_OF_WINDOW = 0.6
BASELINE_DAYS = 14
RECENT_CLEAR_DAYS = 7
MIN_CLEAR_DAYS = 3
DEGRADED_DROP = 0.15
# Week page layout (design units), shared with the Explore tap mapping (kindle_explore): the
# 30-day bar chart and the BY MONTH rows (row i has its text baseline at MONTH_ROW_Y0 + i * step).
WEEK_CHART_LEFT, WEEK_CHART_TOP, WEEK_CHART_BOTTOM = 104.0, 300.0, 638.0
MONTH_ROW_Y0, MONTH_ROW_STEP = 1186.0, 46.0


# --------------------------------------------------------------------------- week: maths


def trend_pct(values: list[float | None]) -> float | None:
    """% change between the mean of the first 7 and the last 7 days (None with < 3 days each)."""
    first = [v for v in values[:7] if v is not None]
    last = [v for v in values[-7:] if v is not None]
    if len(first) < MIN_CLEAR_DAYS or len(last) < MIN_CLEAR_DAYS:
        return None
    a, b = sum(first) / len(first), sum(last) / len(last)
    return (b / a - 1) * 100 if a > 0 else None


def partial_day_kwh(
    day_kwh: float | None, curve: list[tuple[float, float]], until_min: float
) -> float | None:
    """Energy of a past day up to a time of day: its daily total x the share of its power curve
    made by then (the curve without a daily row on its own). None without a curve."""
    total = kr.curve_energy_kwh(curve) if curve else 0.0
    if total <= 0:
        return None
    upto = kr.curve_energy_kwh(curve, until_min)
    return day_kwh * upto / total if day_kwh is not None else upto


def _span(days: list[date]) -> str:
    if not days:
        return ""
    a, b = WEEKDAYS[days[0].weekday()], WEEKDAYS[days[-1].weekday()]
    return a if a == b else f"{a}–{b}"


@dataclass
class WeekCompare:
    this_week: float | None
    this_label: str
    last_week: float | None
    last_label: str


def week_compare(
    daily: dict[date, float],
    today: date,
    today_kwh: float | None,
    last_curve: list[tuple[float, float]],
    as_of: datetime,
) -> WeekCompare:
    """This week (Monday to now, today so far) against the same days and time a week earlier."""
    monday = today - timedelta(days=today.weekday())
    past = [monday + timedelta(days=i) for i in range((today - monday).days)]
    missing = sum(1 for d in past if d not in daily)
    this = sum(daily.get(d, 0.0) for d in past) + (today_kwh or 0.0)
    has_this = any(d in daily for d in past) or today_kwh is not None
    span = _span(past)
    this_label = f"{span} + today so far" if span else "today so far"
    if missing:
        this_label += f" · {missing} day{'s' if missing > 1 else ''} missing"

    last_days = [d - timedelta(days=7) for d in past]
    same_day = today - timedelta(days=7)
    partial = partial_day_kwh(daily.get(same_day), last_curve, kr._minute(as_of))
    lmissing = sum(1 for d in last_days if d not in daily)
    last = None
    if partial is not None or any(d in daily for d in last_days):
        last = sum(daily.get(d, 0.0) for d in last_days) + (partial or 0.0)
    till = f"{WEEKDAYS[same_day.weekday()]} till {as_of:%H:%M}"
    last_label = f"{span} + {till}" if span else till
    if partial is None and last is not None:
        last_label = f"{span} (no curve for last {WEEKDAYS[same_day.weekday()]})"
    if lmissing:
        last_label += f" · {lmissing} day{'s' if lmissing > 1 else ''} missing"
    return WeekCompare(this if has_this else None, this_label, last, last_label)


@dataclass
class WeekPage:
    days: list[tuple[date, float | None]]  # the last 30 full days
    best: tuple[date, float] | None
    lowest: tuple[date, float] | None
    trend: float | None
    trend_weeks: int
    compare: WeekCompare
    months: list[tuple[date, float, bool]]  # (first of month, kWh, current month)
    install_month: date | None  # shown month that started part-way (marked *)
    install_note: str | None


def collect_week(db: Session, plant: Plant, snap: kr.Snapshot, today: date, tz: ZoneInfo) -> WeekPage:
    start = today - timedelta(days=WINDOW_DAYS)
    df = analytics.daily_frame(db, plant, min(start, today - timedelta(days=14)), today - timedelta(days=1))
    daily = (
        {d: float(v) for d, v in zip(df["date"], df["generation_kwh"], strict=False)} if not df.empty else {}
    )
    days = [(start + timedelta(days=i), daily.get(start + timedelta(days=i))) for i in range(WINDOW_DAYS)]
    have = [(d, v) for d, v in days if v is not None]
    last_curve = kr._curve(analytics.intraday(db, plant, today - timedelta(days=7)), tz)
    compare = week_compare(daily, today, snap.today_kwh, last_curve, _as_of(snap))

    items = analytics.monthly_series(db, plant)["items"][-4:]
    months = [
        (date.fromisoformat(it["month"] + "-01"), float(it["total_kwh"]), it["month"] == f"{today:%Y-%m}")
        for it in items
    ]
    first = plant.installation_date or snap.data_since
    install_month = note = None
    if first and first.day > 1 and any(m == first.replace(day=1) for m, _, _ in months):
        install_month = first.replace(day=1)
        why = "install" if plant.installation_date else "first data"
        note = f"* {first:%b} from {first.day} {first:%b} ({why})"
    return WeekPage(
        days=days,
        best=max(have, key=lambda p: p[1]) if have else None,
        lowest=min(have, key=lambda p: p[1]) if have else None,
        trend=trend_pct([v for _, v in days]),
        trend_weeks=round(WINDOW_DAYS / 7),
        compare=compare,
        months=months,
        install_month=install_month,
        install_note=note,
    )


def _as_of(snap: kr.Snapshot) -> datetime:
    """Today's kWh is as of the latest live reading (the last sync), else the clock."""
    t = snap.now_local
    if snap.last_reading_at is not None and not snap.stale and snap.last_reading_at.date() == t.date():
        return min(t, snap.last_reading_at)
    return t


# --------------------------------------------------------------------------- savings


@dataclass
class SavingsPage:
    measured: float | None = None
    measured_bills: int = 0
    estimated: float | None = None  # tariff estimate for days no bill covers yet
    estimated_days: int = 0
    month_estimate: float | None = None  # no bills: this month's tariff estimate
    month_estimate_note: str | None = None
    last_bill: dict[str, Any] | None = None
    next_kind: str = "none"  # ok | due | none (bill_status)
    next_title: str = ""
    next_detail: str = ""
    month_kwh: float | None = None


def next_bill(bills: list[Any], today: date) -> tuple[str, str, str]:
    """(kind, headline, detail) for NEXT BILL, from ``bill_status`` with the reading date."""
    kind, text = kr.bill_status(bills, today)
    upload = "Upload the PDF in the web app → Bills"
    if kind == "none":
        return kind, text, upload
    latest = max(bills, key=lambda b: b.bill_month)
    reading = kr._add_month(latest.reading_to)
    issued = latest.bill_date or latest.reading_to + timedelta(days=5)
    if kind == "due":
        due = kr._add_month(issued)
        return kind, f"Reminder: add the {due:%b} bill (reading ~{reading.day} {reading:%b})", upload
    return kind, f"✓ {text}", f"Next meter reading ~{reading.day} {reading:%b}"


def collect_savings(db: Session, plant: Plant, snap: kr.Snapshot, today: date) -> SavingsPage:
    overview = bills_svc.bills_overview(db, plant)
    page = SavingsPage(month_kwh=snap.month_kwh)
    to_date = overview["summary"].get("to_date")
    if to_date:
        page.measured, page.measured_bills = to_date["measured"], to_date["measured_bills"]
        page.estimated, page.estimated_days = to_date.get("estimated"), to_date.get("estimated_days") or 0
    elif snap.month_kwh is not None:
        sv = analytics.savings(db, plant, today.replace(day=1), today)
        page.month_estimate = sv.get("estimated_value")
        if page.month_estimate is None and sv.get("missing_inputs"):
            page.month_estimate_note = "set the tariff in Settings"
    rows = overview["bills"]
    if rows:
        bill, a = rows[-1]
        page.last_bill = {
            "from": bill.reading_from,
            "to": bill.reading_to,
            "without": (a.get("without_solar") or {}).get("total"),
            "paid": a.get("actual_bill"),
            "saved": a.get("savings"),
            "bought": bill.import_kwh,
            "sold": bill.export_kwh,
            "solar_meter": a.get("generation_kwh"),
            "solar_from": a.get("generation_source"),
            "banked": (a.get("bank") or {}).get("balance_kwh"),
            # what the house used in the bill period (the bills analysis: import + generation -
            # export) and the part of it that came straight from the panels (generation - export)
            "used": a.get("consumption_kwh"),
            "solar_used": a.get("self_consumed_kwh"),
        }
    page.next_kind, page.next_title, page.next_detail = next_bill([b for b, _ in rows], today)
    return page


# --------------------------------------------------------------------------- health: performance


@dataclass
class PerfCheck:
    verdict: str  # degraded | normal | unknown
    days: list[date]
    actual: list[float | None]
    season: list[float | None]  # the baseline's level scaled by the clear-sky irradiance
    reason: str = ""
    base_kwh: float | None = None
    recent_kwh: float | None = None
    kwh_change_pct: float | None = None
    season_change_pct: float | None = None
    index_change_pct: float | None = None
    weeks: int | None = None
    baseline_from: date | None = None


def clear_days(days: list[tuple[date, float | None, float | None]]) -> set[date]:
    """Days with near clear-sky irradiance: within 80 % of the best day within ±3 days and at
    least 60 % of the window's best day (cloudy days would make kWh/irradiance noisy)."""
    sun = {d: g for d, _, g in days if g is not None and g > 0}
    if not sun:
        return set()
    top = max(sun.values())
    out = set()
    for d, g in sun.items():
        near = max(v for k, v in sun.items() if abs((k - d).days) <= 3)
        if g >= CLEAR_OF_NEIGHBOURS * near and g >= CLEAR_OF_WINDOW * top:
            out.add(d)
    return out


def performance_check(
    days: list[tuple[date, float | None, float | None]], cleaned_on: date | None = None
) -> PerfCheck:
    """Performance index = kWh per kWh/m² of tilted-plane irradiance, on clear-ish days.

    Baseline: the first 14 days of the window, or the 14 days after the latest cleaning when it
    falls inside the window (a cleaning resets the baseline). Recent: the last 7 clear-ish days
    after the baseline. More than 15 % lower index than the baseline means output is falling
    faster than the season explains.
    """
    days = sorted(days)
    dates = [d for d, _, _ in days]
    actual = [k for _, k, _ in days]
    sun = {d: g for d, _, g in days if g is not None and g > 0}
    # smooth clear-sky envelope (best irradiance within ±3 days) for the "season only" line
    env = {d: max(v for k, v in sun.items() if abs((k - d).days) <= 3) for d in sun}
    out = PerfCheck("unknown", dates, actual, [None] * len(days))
    if not days or not sun:
        out.reason = "No irradiance stored for these days yet"
        return out
    clear = {d for d in clear_days(days) if dict((d2, k) for d2, k, _ in days).get(d) is not None}
    start = dates[0]
    if cleaned_on is not None and cleaned_on >= start:
        start = cleaned_on + timedelta(days=1)
    out.baseline_from = start
    kwh = {d: k for d, k, _ in days if k is not None}
    base = sorted(d for d in clear if start <= d < start + timedelta(days=BASELINE_DAYS))
    later = sorted(d for d in clear if base and d > base[-1])
    recent = later[-RECENT_CLEAR_DAYS:]
    if len(base) < MIN_CLEAR_DAYS:
        out.reason = (
            f"Cleaned {cleaned_on.day} {cleaned_on:%b}: checking again after a few clear days"
            if cleaned_on is not None and cleaned_on >= dates[0]
            else "Not enough clear days to check yet"
        )
        return out
    base_kwh = sum(kwh[d] for d in base) / len(base)
    base_env = sum(env[d] for d in base) / len(base)
    out.base_kwh = base_kwh
    out.season = [base_kwh * env[d] / base_env if d in env else None for d in dates]
    if len(recent) < MIN_CLEAR_DAYS:
        out.reason = (
            f"Cleaned {cleaned_on.day} {cleaned_on:%b}: checking again after a few clear days"
            if cleaned_on is not None and cleaned_on >= dates[0]
            else "Not enough clear days to check yet"
        )
        return out
    base_idx = sum(kwh[d] for d in base) / sum(sun[d] / 1000 for d in base)
    rec_idx = sum(kwh[d] for d in recent) / sum(sun[d] / 1000 for d in recent)
    out.recent_kwh = sum(kwh[d] for d in recent) / len(recent)
    out.kwh_change_pct = (out.recent_kwh / base_kwh - 1) * 100
    out.season_change_pct = (
        sum(sun[d] for d in recent) / len(recent) / (sum(sun[d] for d in base) / len(base)) - 1
    ) * 100
    out.index_change_pct = (rec_idx / base_idx - 1) * 100
    mid = lambda ds: sum((d - ds[0]).days for d in ds) / len(ds)  # noqa: E731
    gap = (recent[0] - base[0]).days + mid(recent) - mid(base)
    out.weeks = max(1, round(gap / 7))
    out.verdict = "degraded" if rec_idx < base_idx * (1 - DEGRADED_DROP) else "normal"
    return out


# --------------------------------------------------------------------------- health: status rows


@dataclass
class StatusRow:
    label: str
    state: str
    tone: str  # ok (dot) | bad (pill) | plain (bold text)
    detail: str = ""


@dataclass
class HealthPage:
    perf: PerfCheck
    rows: list[StatusRow] = field(default_factory=list)
    winter: bool = False


def _every(seconds: int) -> str:
    m = max(1, seconds // 60)
    return f"every {m // 60} h" if m % 60 == 0 else f"every {m} min"


def _sync_row(
    label: str, log: SyncLog | None, now: datetime, tz: ZoneInfo, enabled: bool, every: str
) -> StatusRow:
    if log is None:
        return StatusRow(label, "—", "plain", "no runs yet" if enabled else "not scheduled")
    at = (log.finished_at or log.started_at).astimezone(tz)
    when = kr._when(at, now)
    detail = f"{when} · {every}, daytime" if enabled else f"{when} · not scheduled"
    if log.status == SyncStatus.FAILED:
        return StatusRow(label, "Failed", "bad", detail)
    if log.status == SyncStatus.RUNNING:
        return StatusRow(label, "Running", "plain", detail)
    return StatusRow(label, "OK", "ok", detail)


def collect_health(db: Session, plant: Plant, snap: kr.Snapshot, today: date, tz: ZoneInfo) -> HealthPage:
    now = snap.now_local
    settings = get_settings()
    start = today - timedelta(days=WINDOW_DAYS)
    df = analytics.daily_frame(db, plant, start, today - timedelta(days=1))
    w = analytics.weather_daily_frame(db, plant, start, today - timedelta(days=1))
    kwh = (
        {d: float(v) for d, v in zip(df["date"], df["generation_kwh"], strict=False)} if not df.empty else {}
    )
    gti = {
        d: float(v)
        for d, v in zip(w["date"], w["gti_wh"], strict=False)
        if v is not None and not (isinstance(v, float) and math.isnan(v))
    }
    cleaning = db.scalar(
        select(PanelCleaning)
        .where(PanelCleaning.plant_id == plant.id, PanelCleaning.cleaned_on <= today)
        .order_by(desc(PanelCleaning.cleaned_on))
        .limit(1)
    )
    days = [(start + timedelta(days=i),) for i in range(WINDOW_DAYS)]
    perf = performance_check(
        [(d, kwh.get(d), gti.get(d)) for (d,) in days], cleaning.cleaned_on if cleaning else None
    )

    rows: list[StatusRow] = []
    if snap.now_kw is not None and not snap.stale and snap.last_reading_at is not None:
        rows.append(StatusRow("Inverter", "Live", "ok", f"last reading {snap.last_reading_at:%H:%M}"))
    elif snap.asleep and snap.last_reading_at is not None:
        rows.append(StatusRow("Inverter", "Asleep", "ok", f"since {kr._when(snap.last_reading_at, now)}"))
    elif snap.last_reading_at is not None:
        rows.append(
            StatusRow("Inverter", "No data", "bad", f"last reading {kr._when(snap.last_reading_at, now)}")
        )
    else:
        rows.append(StatusRow("Inverter", "No data", "bad", "no readings yet"))

    logs = {
        r.source: r
        for r in db.scalars(
            select(SyncLog)
            .where(SyncLog.plant_id == plant.id, SyncLog.source.in_(("sems", "weather", "ml")))
            .distinct(SyncLog.source)
            .order_by(SyncLog.source, desc(SyncLog.started_at))
        )
    }
    sems_on = settings.sems_sync_enabled and settings.sems_configured
    rows.append(
        _sync_row(
            "SEMS sync", logs.get("sems"), now, tz, sems_on, _every(settings.sems_sync_interval_seconds)
        )
    )
    rows.append(
        _sync_row(
            "Weather",
            logs.get("weather"),
            now,
            tz,
            settings.weather_sync_enabled,
            _every(settings.weather_sync_interval_seconds),
        )
    )

    model = db.scalar(
        select(ModelVersion)
        .where(ModelVersion.plant_id == plant.id, ModelVersion.is_active.is_(True))
        .order_by(desc(ModelVersion.trained_at))
        .limit(1)
    )
    ml = logs.get("ml")
    if model is None:
        rows.append(StatusRow("Forecast model", "None", "plain", "train one in the web app"))
    elif trained_on_synthetic(model.data_sources):
        rows.append(StatusRow("Forecast model", "Demo data", "bad", "trained on demo data: retrain"))
    else:
        mae = ((model.metrics or {}).get("test") or {}).get("mae")
        t = model.trained_at.astimezone(tz)
        detail = f"retrained {t.day} {t:%b %H:%M}" + (f" · ±{mae:.1f} kWh" if mae is not None else "")
        failed = ml is not None and ml.status == SyncStatus.FAILED
        rows.append(
            StatusRow("Forecast model", "Failed" if failed else "OK", "bad" if failed else "ok", detail)
        )

    n = (
        db.scalar(
            select(func.count()).where(Anomaly.plant_id == plant.id, Anomaly.status == AnomalyStatus.OPEN)
        )
        or 0
    )
    if n:
        rows.append(StatusRow("Alerts", f"{n} open", "bad", "see the web app"))
    else:
        rows.append(StatusRow("Alerts", "None", "plain", "no open anomalies"))

    if cleaning is not None:
        ago = (today - cleaning.cleaned_on).days
        when = "today" if ago == 0 else f"{ago} day{'s' if ago > 1 else ''} ago"
        rows.append(
            StatusRow("Panels cleaned", f"{cleaning.cleaned_on.day} {cleaning.cleaned_on:%b}", "plain", when)
        )
    else:
        rows.append(StatusRow("Panels cleaned", "—", "plain", "log it in the web app"))

    north = (plant.latitude or 0) >= 0
    winter = today.month in ((10, 11, 12, 1, 2) if north else (4, 5, 6, 7, 8))
    return HealthPage(perf=perf, rows=rows, winter=winter)


# --------------------------------------------------------------------------- collect / draw


def collect_page(db: Session, plant: Plant, snap: kr.Snapshot, page: str) -> Any:
    tz = ZoneInfo(plant.timezone or "UTC")
    today = snap.now_local.date()
    if page == "week":
        return collect_week(db, plant, snap, today, tz)
    if page == "savings":
        return collect_savings(db, plant, snap, today)
    if page == "health":
        return collect_health(db, plant, snap, today, tz)
    raise ValueError(f"unknown page {page!r}")


M, R = kr.M, kr.R
BLACK, MID, LIGHT, FAINT, WHITE = kr.BLACK, kr.MID, kr.LIGHT, kr.FAINT, kr.WHITE


def whole_kwh(v: float) -> str:
    """Month-sized totals: whole kWh from 10 up (39 kWh), one decimal below."""
    return f"{v:,.0f}" if abs(v) >= 10 else kr.fmt_kwh(v)


def _title(c: kr.Canvas, text: str, right: str = ""):
    c.text(M, 250, text, 44, True)
    if right:
        c.text(R, 250, right, 30, anchor="rs")


def draw_week(c: kr.Canvas, p: WeekPage):
    _title(c, "LAST 30 DAYS", "kWh per day")
    left, top, bottom = WEEK_CHART_LEFT, WEEK_CHART_TOP, WEEK_CHART_BOTTOM
    vals = [v for _, v in p.days if v is not None]
    if not vals:
        c.text((M + R) / 2, (top + bottom) / 2, "No daily data in the last 30 days", 36, anchor="ms")
    else:
        y_top = max(vals) * 1.05

        def py(v: float) -> float:
            return bottom - v / y_top * (bottom - top)

        k = 5
        while k <= y_top:
            c.hline(py(k), left, R, width=2, fill=FAINT)
            c.text(left - 14, py(k) + 10, f"{k}", 30, anchor="rs")
            k += 5
        slot = (R - left) / len(p.days)
        for i, (d, v) in enumerate(p.days):
            x0 = left + slot * i + slot * 0.1
            if v is not None:
                c.rect(x0, py(v), x0 + slot * 0.8, bottom, fill=BLACK)
            if d.weekday() == 0:
                c.text(x0 + slot * 0.4, 678, f"{d.day} {d:%b}", 28, anchor="ms")
        c.hline(bottom, left, R, width=4)

    # best / lowest / trend
    c.text(M, 740, "Best", 30, True)
    c.text(378, 740, "Lowest", 30, True)
    c.text(R, 740, "Trend", 30, True, anchor="rs")
    if p.best:
        s = f"{kr.fmt_kwh(p.best[1])} kWh · {p.best[0].day} {p.best[0]:%b}"
        c.text(M, 790, s, c.fit(s, 34, False, 368 - M - 12), False)
    if p.lowest:
        s = f"{kr.fmt_kwh(p.lowest[1])} kWh · {p.lowest[0].day} {p.lowest[0]:%b}"
        c.text(368, 790, s, c.fit(s, 34, False, 330), False)
    if p.trend is not None:
        arrow = "↓" if p.trend < -0.5 else "↑" if p.trend > 0.5 else "→"
        s = f"{arrow} {abs(p.trend):.0f}% / {p.trend_weeks} wks"
        c.text(R, 790, s, c.fit(s, 34, True, 300), True, anchor="rs")
    else:
        c.text(R, 790, "—", 34, True, anchor="rs")
    c.hline(840, width=3)

    # this week vs the same time last week
    cmp_ = p.compare
    for x, label, value, sub in (
        (M, "THIS WEEK", cmp_.this_week, cmp_.this_label),
        (558, "SAME TIME LAST WEEK", cmp_.last_week, cmp_.last_label),
    ):
        c.text(x, 904, label, 34, True)
        kr._value_unit(
            c, x, 990, kr.fmt_kwh(value) if value is not None else "—", 84, "kWh", 42, missing="No data"
        )
        c.text(x, 1036, sub, c.fit(sub, 28, False, (558 - M - 24) if x == M else (R - 558)))
    c.hline(1076, width=3)

    # by month
    if not p.months:
        return
    c.text(M, 1136, "BY MONTH", 34, True)
    top_kwh = max(v for _, v, _ in p.months) or 1.0
    bar_l, bar_r = 158.0, 800.0
    for i, (m, v, current) in enumerate(p.months):
        y = MONTH_ROW_Y0 + MONTH_ROW_STEP * i
        mark = "*" if m == p.install_month else ""
        c.text(M, y, f"{m:%b}{mark}", 32, True)
        x1 = bar_l + (bar_r - bar_l) * max(v, 0) / top_kwh
        if current:
            c.rect(bar_l, y - 27, max(x1, bar_l + 8), y + 1, fill=LIGHT, outline=BLACK, width=2)
        else:
            c.rect(bar_l, y - 27, max(x1, bar_l + 4), y + 1, fill=BLACK)
        c.text(R, y, f"{whole_kwh(v)} kWh" + (" so far" if current else ""), 30, anchor="rs")
    if p.install_note:
        c.text(M, 1366, p.install_note, 24)


def _split_bar(c: kr.Canvas, top: float, share: float, left: str, right: str) -> float:
    """A full-width bar: black for ``share`` (0..1) with ``left`` in white, light grey for the rest
    with ``right``. Labels that do not fit their part are left out. Returns the next text baseline."""
    bot = top + 48
    split = M + (R - M) * min(max(share, 0.0), 1.0)
    c.rect(M, top, R, bot, fill=LIGHT)
    c.rect(M, top, split, bot, fill=BLACK)
    c.rect(M, top, R, bot, outline=BLACK, width=3)
    if c.width(left, 30, True) + 24 < split - M:
        c.text(M + 12, bot - 14, left, 30, True, fill=WHITE)
    if c.width(right, 30, True) + 24 < R - split:
        c.text(R - 12, bot - 14, right, 30, True, anchor="rs")
    return bot + 38


def draw_savings(c: kr.Canvas, p: SavingsPage, currency: str):
    _title(c, "SAVINGS & BILLS")
    money = lambda v: kr.fmt_money(v, currency)  # noqa: E731
    y = 330
    if p.measured is not None:
        c.text(M, y, "SAVED SO FAR", 34, True)
        c.text(M, 470, money(p.measured), 140, True)
        bills = f"{p.measured_bills} bill{'s' if p.measured_bills != 1 else ''}"
        if p.estimated:
            c.text(M, 516, f"Measured from {bills}", 30)
            est = f"+ ~{money(p.estimated)} estimated for {p.estimated_days} days not billed yet"
            c.text(M, 554, c.ellipsize(est, 30, False, R - M), 30)
            rule = 584
        else:
            c.text(M, 520, f"Measured from {bills} · add later bills to grow this", 30)
            rule = 560
    else:
        c.text(M, y, "SAVED (ESTIMATE)", 34, True)
        if p.month_estimate is not None:
            c.text(M, 470, "~" + money(p.month_estimate), 140, True)
            c.text(M, 520, "This month, from the tariff in Settings · no bills yet", 30)
        else:
            c.text(M, 440, "No bills yet", 72, True)
            c.text(M, 520, p.month_estimate_note or "Upload a bill to measure the savings", 30)
        rule = 560
    c.hline(rule, width=3)

    y = rule + 48
    lb = p.last_bill
    if lb is not None:
        c.text(M, y, "LAST BILL", 34, True)
        c.text(R, y, f"{lb['from'].day} {lb['from']:%b} – {lb['to'].day} {lb['to']:%b}", 30, anchor="rs")
        y += 68
        for label, v, bold in (
            ("Without solar", lb["without"], False),
            ("You paid", lb["paid"], False),
            ("Saved", lb["saved"], True),
        ):
            if v is None:
                continue
            c.text(M, y, label, 40, bold)
            c.text(R, y, money(v), 40, True, anchor="rs")
            y += 62
        bought, sold = lb["bought"] or 0.0, lb["sold"] or 0.0
        used, solar_used = lb.get("used"), lb.get("solar_used")
        y += 8
        if used and used > 0 and solar_used is not None:
            # what the house used, split into units from the grid and units straight from the panels
            c.text(M, y, f"Used {used:.0f} units", 32, True)
            c.text(
                R,
                y,
                f"{bought / used * 100:.0f}% grid · {solar_used / used * 100:.0f}% solar",
                28,
                anchor="rs",
            )
            y = _split_bar(c, y + 30, bought / used, f"From grid {bought:.0f}", f"Solar {solar_used:.0f}")
            parts = []
            if lb["solar_meter"] is not None:
                parts.append(f"Solar made {lb['solar_meter']:.0f}")
            parts.append(f"sold {sold:.0f}")
            if lb["banked"] is not None:
                parts.append(f"banked {lb['banked']:.0f} units")
            line = " · ".join(parts)
            c.text(M, y, line, c.fit(line, 30, False, R - M))
        elif bought + sold > 0:  # no generation figure: bought vs sold only
            c.text(M, y, "Grid this bill (units)", 30, True)
            y = _split_bar(c, y + 32, bought / (bought + sold), f"Bought {bought:.0f}", f"Sold {sold:.0f}")
            if lb["banked"] is not None:
                c.text(M, y, f"banked {lb['banked']:.0f} units", 30)
        y += 54
        c.hline(y, width=3)
        y += 48

    c.text(M, y, "NEXT BILL", 34, True)
    y += 76
    if p.next_kind == "ok":
        c.text(M, y, p.next_title, 34)
    else:
        title = c.ellipsize(p.next_title, 34, True, R - M - 30)
        c.pill(M, y, title, 34)
    c.text(M, y + 66, p.next_detail, 30)
    if p.month_kwh is not None and y + 66 <= 1262:
        c.hline(1290, width=3)
        c.text(M, 1335, f"This month so far: {whole_kwh(p.month_kwh)} kWh generated", 34)


def _signed(v: float) -> str:
    r = round(v)
    return f"{'+' if r > 0 else '−' if r < 0 else ''}{abs(r)}%"


def perf_lines(p: PerfCheck, winter: bool) -> list[str]:
    if p.verdict == "unknown" or p.base_kwh is None or p.recent_kwh is None:
        return [p.reason] if p.reason else []
    season = p.season_change_pct or 0.0
    first = (
        f"Clear-sky days: {p.base_kwh:.1f} → ~{p.recent_kwh:.0f} kWh in {p.weeks} "
        f"week{'s' if p.weeks != 1 else ''} ({_signed(p.kwh_change_pct or 0)})."
    )
    if p.verdict == "degraded":
        days = "Shorter winter days" if winter else "Weaker sun"
        second = (
            f"{days} explain only ~{abs(season):.0f}%."
            if season < 0
            else f"The sun did not get weaker ({_signed(season)})."
        )
        cause = "a growing winter shadow" if winter else "new shade"
        return [first, second, f"Likely dust on panels or {cause}."]
    return [
        f"Clear-sky days: {p.base_kwh:.1f} → {p.recent_kwh:.1f} kWh in {p.weeks} week{'s' if p.weeks != 1 else ''}.",
        f"Per unit of sunshine: {_signed(p.index_change_pct or 0)} (more than −15% would be a problem).",
    ]


def _perf_chart(c: kr.Canvas, p: PerfCheck, top: float, bottom: float, label_y: float):
    left = 104.0
    vals = [v for v in p.actual + p.season if v is not None]
    if not vals:
        return
    lo = math.floor(min(vals) / 2) * 2
    hi = math.ceil(max(vals) / 2) * 2
    if hi - lo < 4:
        hi = lo + 4
    n = len(p.days)

    def px(i: int) -> float:
        return left + (R - left) * i / max(n - 1, 1)

    def py(v: float) -> float:
        return bottom - (v - lo) / (hi - lo) * (bottom - top)

    for k in range(lo, hi + 1, 2):
        c.hline(py(k), left, R, width=2, fill=LIGHT)
        c.text(left - 14, py(k) + 10, f"{k}", 28, anchor="rs")

    def runs(series: list[float | None]) -> list[list[tuple[float, float]]]:
        out: list[list[tuple[float, float]]] = [[]]
        for i, v in enumerate(series):
            if v is None:
                out.append([])
            else:
                out[-1].append((px(i), py(v)))
        return [r for r in out if r]

    for run in runs(p.season):
        if len(run) >= 2:
            c.dashed(run, dash=22, gap=16, width=2.5)
    for run in runs(p.actual):
        pts = [(x * c.sx, y * c.sy) for x, y in run]
        if len(pts) >= 2:
            c.d.line(pts, fill=BLACK, width=max(2, round(5 * c.sf)), joint="curve")
        else:
            c.circle(run[0][0], run[0][1], 4, fill=BLACK)
    # labels last, on white, so they stay readable where the two lines meet
    last_season = next((v for v in reversed(p.season) if v is not None), None)
    last_actual = next((v for v in reversed(p.actual) if v is not None), None)
    season_y = py(last_season) - 14 if last_season is not None else None
    if last_actual is not None:
        y = min(py(last_actual) + 40, bottom + 30)
        if season_y is not None and abs(y - season_y) < 34:
            y = season_y + 36
        w = c.width("actual", 26, True)
        c.rect(R - w - 8, y - 24, R, y + 6, fill=WHITE)
        c.text(R, y, "actual", 26, True, anchor="rs")
    if season_y is not None:
        w = c.width("season only", 26, False)
        c.rect(R - w - 8, season_y - 24, R, season_y + 6, fill=WHITE)
        c.text(R, season_y, "season only", 26, anchor="rs")
    c.text(left, label_y, f"{p.days[0].day} {p.days[0]:%b}", 26)
    c.text(R, label_y, f"{p.days[-1].day} {p.days[-1]:%b}", 26, anchor="rs")


def draw_health(c: kr.Canvas, h: HealthPage):
    _title(c, "SYSTEM HEALTH")
    p = h.perf
    lines = perf_lines(p, h.winter)
    if p.verdict == "degraded":
        c.pill(M, 336, "Check: output falling faster than the season", 36)
    elif p.verdict == "normal":
        c.text(M, 334, "Output normal for the weather", 38, True)
    else:
        c.text(M, 334, "Performance check", 38, True)
    for i, line in enumerate(lines[:3]):
        c.text(M, 396 + 44 * i, line, c.fit(line, 30, False, R - M))
    has_chart = any(v is not None for v in p.actual)
    if has_chart:
        _perf_chart(c, p, 530, 740, 786)
    if p.verdict == "degraded":
        s = "Try cleaning the panels. If this line jumps up, it was dust."
        c.text(M, 840, s, c.fit(s, 28, True, R - M), True)
    c.hline(888, width=3)

    for i, row in enumerate(h.rows[:6]):
        y = 948 + 68 * i
        c.text(M, y, row.label, 36, True)
        x = 428.0
        if row.tone == "ok":
            c.circle(x + 16, y - 13, 10, fill=BLACK)
            c.text(x + 40, y, row.state, 36, True)
            end = x + 40 + c.width(row.state, 36, True)
        elif row.tone == "bad":
            c.pill(x, y, row.state, 32)
            end = x + c.width(row.state, 32, True) + 32 * 0.7
        else:
            c.text(x, y, row.state, 36, True)
            end = x + c.width(row.state, 36, True)
        if row.detail:
            avail = R - end - 20
            size = max(22.0, c.fit(row.detail, 28, False, avail))
            c.text(R, y, c.ellipsize(row.detail, size, False, avail), size, anchor="rs")


def draw_page(c: kr.Canvas, snap: kr.Snapshot):
    data = snap.page_data
    if isinstance(data, WeekPage):
        draw_week(c, data)
    elif isinstance(data, SavingsPage):
        draw_savings(c, data, snap.currency)
    elif isinstance(data, HealthPage):
        draw_health(c, data)
