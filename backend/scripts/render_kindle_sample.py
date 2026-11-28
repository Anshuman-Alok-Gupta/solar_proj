"""Render the Kindle dashboard PNG for a plant from the configured database (layout check).

    uv run python scripts/render_kindle_sample.py OUT.png [--plant 1] [--at 2026-11-12T13:00]
        [--name "Home rooftop"] [--battery 87] [--w 1072] [--h 1448] [--rotate 0]

``--at`` pins the clock (plant-local time) for the whole data pipeline, so a past day of a local
copy of the data can be shown as if it were now. ``--name`` replaces the plant name in the image
(keep personal names out of committed screenshots). Read-only, and refuses non-local databases
unless ``--allow-remote`` is given.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.db.models import Plant
from app.db.session import SessionLocal
from app.services import analytics, kindle_render


def _freeze(at: datetime) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: D401 - same signature as datetime.now
            return at.astimezone(tz) if tz else at.replace(tzinfo=None)

    analytics.datetime = Frozen  # type: ignore[misc]
    kindle_render.datetime = Frozen  # type: ignore[misc]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--plant", type=int, default=1)
    ap.add_argument("--at", help="plant-local time, e.g. 2026-11-12T13:00")
    ap.add_argument("--name")
    ap.add_argument("--battery", type=int)
    ap.add_argument("--w", type=int, default=kindle_render.BASE_W)
    ap.add_argument("--h", type=int, default=kindle_render.BASE_H)
    ap.add_argument("--rotate", type=int, default=0)
    ap.add_argument("--allow-remote", action="store_true")
    args = ap.parse_args()

    host = urlparse(get_settings().database_url.replace("+psycopg", "")).hostname
    if host not in ("localhost", "127.0.0.1", "::1", "db") and not args.allow_remote:
        print(f"refusing to read a non-local database ({host}); pass --allow-remote", file=sys.stderr)
        return 2

    with SessionLocal() as db:
        plant = db.get(Plant, args.plant)
        if plant is None:
            print(f"plant {args.plant} not found", file=sys.stderr)
            return 1
        now = None
        if args.at:
            now = datetime.fromisoformat(args.at).replace(tzinfo=ZoneInfo(plant.timezone or "UTC"))
            _freeze(now)
        snap = kindle_render.collect(db, plant, now)
    if args.name:
        snap.plant_name = args.name
    img = kindle_render.draw(snap, args.w, args.h, battery=args.battery)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(kindle_render.to_png(img, args.rotate))
    print(f"wrote {args.out} ({'night' if snap.night else 'day'} screen, has_data={snap.has_data})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
