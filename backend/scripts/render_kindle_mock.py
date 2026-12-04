"""Render the Kindle dashboard from made-up values (no database), for layout checks and the README.

    uv run python scripts/render_kindle_mock.py ../docs/screenshots

Writes kindle-v2-day.png (12:20, on track), kindle-v2-morning.png (07:45, too early for a pace),
kindle-v2-cloudy.png (13:10, behind, clouds), kindle-v2-night.png (21:05) and the touch pages
kindle-page-today/week/savings/health.png, kindle-page-health-normal.png and
kindle-page-savings-nobills.png. Every number is invented: the pace, chart scale, sky icons, week
maths, next-bill wording and the performance check are computed by the renderer's own functions
from these inputs (the money figures of the savings page come straight from the inputs).
"""

from __future__ import annotations

import argparse
import math
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.services import kindle_pages as kp
from app.services import kindle_render as kr

TZ = ZoneInfo("Asia/Kolkata")
DAY = date(2026, 12, 4)
LAT, LON = 18.52, 73.86


def _curve(rise: float, sett: float, peak_w: float, until: float, seed: int, clouds=()) -> list:
    """5-minute power curve: a sine-shaped clear day, with dips at the (start, end, factor) clouds."""
    rnd = random.Random(seed)
    out = []
    m = math.ceil((rise + 20) / 5) * 5
    while m <= min(until, sett - 20):
        f = (m - rise - 20) / (sett - rise - 40)
        w = peak_w * math.sin(math.pi * f) ** 1.25 * (1 + rnd.uniform(-0.03, 0.03))
        for a, b, k in clouds:
            if a <= m <= b:
                w *= k
        out.append((float(m), max(0.0, w)))
        m += 5
    return out


def _snapshot(
    at: datetime, *, today_curve: list, sky: list, today_kwh: float, fc_today: float
) -> kr.Snapshot:
    rise, sett = kr.sun_times(at.date(), LAT, LON, TZ)
    y_rise, y_sett = (kr._minute(t) for t in kr.sun_times(at.date() - timedelta(days=1), LAT, LON, TZ))
    yesterday = _curve(y_rise, y_sett, 1720, 24 * 60, seed=1, clouds=[(780, 810, 0.75), (835, 850, 0.7)])
    week_vals = [11.9, 10.1, 10.9, 10.4, 10.9, 11.9, round(kr.curve_energy_kwh(yesterday), 1)]
    snap = kr.Snapshot(
        plant_name="Home rooftop",
        now_local=at,
        has_data=True,
        sunrise=rise,
        sunset=sett,
        capacity_kw=5.0,
        today_kwh=today_kwh,
        today_is_partial=True,
        yesterday_kwh=week_vals[-1],
        lifetime_kwh=1043.6,
        data_since=date(2026, 9, 12),
        month_kwh=round(sum(week_vals[-3:]) + today_kwh, 1),
        forecast={
            "predicted_kwh": 11.7,
            "lower_kwh": 9.8,
            "upper_kwh": 12.6,
            "weather_input_kind": "forecast",
        },
        today_forecast={
            "predicted_kwh": fc_today,
            "lower_kwh": None,
            "upper_kwh": None,
            "weather_input_kind": "forecast",
        },
        saved_to_date=5893.0,
        saved_measured=4547.0,
        saved_estimated=1346.0,
        bill_status=("ok", "November bill uploaded"),
        yesterday_curve=yesterday,
        sky=sky,
        week=[(DAY - timedelta(days=7 - i), v) for i, v in enumerate(week_vals)] + [(DAY, today_kwh)],
    )
    snap.curve = today_curve
    if today_curve:
        m, w = max(today_curve, key=lambda p: p[1])
        snap.peak_w, snap.peak_at = w, f"{int(m) // 60:02d}:{int(m) % 60:02d}"
        last = today_curve[-1]
        snap.now_kw = last[1] / 1000
        snap.last_reading_at = datetime.combine(at.date(), datetime.min.time(), tzinfo=TZ) + timedelta(
            minutes=last[0]
        )
        snap.reading_age_min = round((at - snap.last_reading_at).total_seconds() / 60)
    snap.night = at >= sett
    kr._set_pace(snap)
    return snap


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out_dir", type=Path)
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    rise, sett = (kr._minute(t) for t in kr.sun_times(DAY, LAT, LON, TZ))

    def at(h: int, m: int) -> datetime:
        return datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=TZ)

    clear_sky = [
        (h, c) for h, c in zip(range(6, 18), [5, 4, 6, 8, 5, 22, 25, 28, 60, 72, 80, 18], strict=True)
    ]
    cloudy_sky = [
        (h, c) for h, c in zip(range(6, 18), [40, 55, 75, 85, 90, 78, 65, 72, 88, 92, 70, 50], strict=True)
    ]

    full = _curve(rise, sett, 1900, 24 * 60, seed=7, clouds=[(630, 640, 0.85), (715, 722, 0.4)])
    scenes = {
        "day": (at(12, 20), [p for p in full if p[0] <= 735], clear_sky, 11.1),
        "morning": (at(7, 45), [p for p in full if p[0] <= 460], clear_sky, 11.1),
        "cloudy": (
            at(13, 10),
            _curve(
                rise, sett, 1500, 785, seed=3, clouds=[(540, 600, 0.45), (640, 700, 0.35), (730, 785, 0.5)]
            ),
            cloudy_sky,
            8.4,
        ),
        "night": (at(21, 5), full, clear_sky, 11.1),
    }
    for name, (now, curve, sky, fc_today) in scenes.items():
        kwh = round(kr.curve_energy_kwh(curve), 1)
        snap = _snapshot(now, today_curve=curve, sky=sky, today_kwh=kwh, fc_today=fc_today)
        if name == "night":
            snap.now_kw, snap.asleep = None, True
            snap.today_is_partial = False
        img = kr.draw(snap, battery=74 if name != "night" else None)
        path = args.out_dir / f"kindle-v2-{name}.png"
        path.write_bytes(kr.to_png(img))
        print(f"wrote {path} (today {kwh} kWh, pace {snap.pace_status}, expected {snap.expected_by_now})")
        if name == "day":
            _pages(snap, full, args.out_dir)
    return 0


def _month_days(dust: float, seed: int) -> list[tuple[date, float, float]]:
    """30 days to yesterday: (date, kWh, tilted irradiance Wh/m2). The sun weakens ~8 % over the
    month; ``dust`` is the extra loss by the last day; two cloudy days."""
    rnd = random.Random(seed)
    start = DAY - timedelta(days=30)
    out = []
    for i in range(30):
        season = 1 - 0.085 * i / 29
        gti = 6200 * season * (0.6 if i in (13, 24) else 1.0) * (1 + rnd.uniform(-0.01, 0.01))
        kwh = 15.4 * (1 - dust * i / 29) * gti / 6200 * (1 + rnd.uniform(-0.015, 0.015))
        out.append((start + timedelta(days=i), round(kwh, 1), gti))
    return out


def _pages(day: kr.Snapshot, full_curve: list, out_dir: Path) -> None:
    def save(name: str, page: str, data) -> None:
        day.page, day.page_data = page, data
        (out_dir / f"kindle-page-{name}.png").write_bytes(
            kr.to_png(kr.draw(day, battery=74, refresh="12:32"))
        )
        print(f"wrote kindle-page-{name}.png")

    day.page, day.page_data = "today", None
    (out_dir / "kindle-page-today.png").write_bytes(kr.to_png(kr.draw(day, battery=74, refresh="12:32")))

    month = _month_days(dust=0.22, seed=5)
    daily = {d: k for d, k, _ in month}
    last_fri = _curve(
        *(kr._minute(t) for t in kr.sun_times(DAY - timedelta(days=7), LAT, LON, TZ)), 1950, 1440, 9
    )
    compare = kp.week_compare(daily, DAY, day.today_kwh, last_fri, day.last_reading_at)
    have = [(d, k) for d, k in daily.items()]
    week = kp.WeekPage(
        days=[(d, k) for d, k, _ in month],
        best=max(have, key=lambda p: p[1]),
        lowest=min(have, key=lambda p: p[1]),
        trend=kp.trend_pct([k for _, k, _ in month]),
        trend_weeks=4,
        compare=compare,
        months=[
            (date(2026, 9, 1), 287.0, False),
            (date(2026, 10, 1), 462.0, False),
            (date(2026, 11, 1), 391.0, False),
            (date(2026, 12, 1), 39.0, True),
        ],  # fmt: skip
        install_month=date(2026, 9, 1),
        install_note="* Sep from 12 Sep (install)",
    )
    save("week", "week", week)

    oct_bill = SimpleNamespace(
        bill_month=date(2026, 10, 1), bill_date=date(2026, 10, 20), reading_to=date(2026, 10, 14)
    )
    kind, title, detail = kp.next_bill([oct_bill], DAY)
    savings = kp.SavingsPage(
        measured=4547.0, measured_bills=1, estimated=1346.0, estimated_days=50, month_kwh=39.0,
        last_bill={"from": date(2026, 9, 19), "to": date(2026, 10, 14), "without": 4992.0, "paid": 445.0,
                   "saved": 4547.0, "bought": 170.0, "sold": 302.0, "solar_meter": 456.0, "solar_from": "bill",
                   "banked": 202.0, "used": 324.0, "solar_used": 154.0},
        next_kind=kind, next_title=title, next_detail=detail,
    )  # fmt: skip
    save("savings", "savings", savings)
    kind, title, detail = kp.next_bill([], DAY)
    save("savings-nobills", "savings", kp.SavingsPage(month_estimate=312.0, month_kwh=39.0,
         next_kind=kind, next_title=title, next_detail=detail))  # fmt: skip

    def rows(cleaned: str, ago: str) -> list:
        return [
            kp.StatusRow("Inverter", "Live", "ok", "last reading 12:15"),
            kp.StatusRow("SEMS sync", "OK", "ok", "12:15 · every 15 min, daytime"),
            kp.StatusRow("Weather", "OK", "ok", "12:00 · every 1 h, daytime"),
            kp.StatusRow("Forecast model", "OK", "ok", "retrained 3 Dec 21:00 · ±0.7 kWh"),
            kp.StatusRow("Alerts", "None", "plain", "no open anomalies"),
            kp.StatusRow("Panels cleaned", cleaned, "plain", ago),
        ]

    save(
        "health",
        "health",
        kp.HealthPage(kp.performance_check(month), rows("—", "log it in the web app"), True),
    )
    clean = _month_days(dust=0.0, seed=6)
    save(
        "health-normal",
        "health",
        kp.HealthPage(kp.performance_check(clean), rows("2 Nov", "32 days ago"), True),
    )


if __name__ == "__main__":
    raise SystemExit(main())
