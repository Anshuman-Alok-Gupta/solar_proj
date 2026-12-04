"""Render the Kindle dashboard from made-up values (no database), for layout checks and the README.

    uv run python scripts/render_kindle_mock.py ../docs/screenshots

Writes kindle-v2-day.png (12:20, on track), kindle-v2-morning.png (07:45, too early for a pace),
kindle-v2-cloudy.png (13:10, behind, clouds) and kindle-v2-night.png (21:05). Every number is
invented: the pace, chart scale and sky icons are computed by the renderer from these inputs.
"""

from __future__ import annotations

import argparse
import math
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
