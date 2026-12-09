"""Render a Kindle Explore screen (day view or month calendar) from the configured database.

    uv run python scripts/render_kindle_explore.py OUT.png --at 2026-12-10T12:00 \
        [--view day|month] [--date 2026-12-07] [--month 2026-11] [--compare cleaning] \
        [--zoom day|morning|afternoon] [--cursor 11:30] [--plant 1]

``--at`` pins "today" (plant-local time). Read-only, and refuses non-local databases unless
``--allow-remote`` is given (like render_kindle_sample.py). Prints the X-Explore-State it would send.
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
from app.services import kindle_explore


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--plant", type=int, default=1)
    ap.add_argument("--at", help="plant-local time, e.g. 2026-12-10T12:00")
    ap.add_argument("--view", default="day", choices=kindle_explore.VIEWS)
    ap.add_argument("--date")
    ap.add_argument("--month")
    ap.add_argument("--compare", default="none", choices=kindle_explore.COMPARES)
    ap.add_argument("--zoom", default="day", choices=tuple(kindle_explore.ZOOMS))
    ap.add_argument("--cursor")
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
        today = kindle_explore.plant_today(plant, now)
        state = kindle_explore.parse_state(
            args.view, args.date, args.month, args.compare, args.zoom, args.cursor, today
        )
        png, shown = kindle_explore.render(db, plant, state, now=now)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(png)
    print(f"wrote {args.out}  X-Explore-State: {shown.header()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
