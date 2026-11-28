#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import create_app
from app.video_shorts.services.db import get_db_readonly
from app.video_shorts.services.niche_monthly_report import (
    backfill_monthly_winners,
    seed_month_end_snapshots,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed monthly niche report data without sending email.")
    parser.add_argument("--month", required=True, help="Closed report month, YYYY-MM")
    parser.add_argument("--as-of", help="Measurement date, YYYY-MM-DD (defaults to today)")
    args = parser.parse_args()
    month = date.fromisoformat(f"{args.month}-01")
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    app = create_app()
    with app.app_context():
        snapshot = seed_month_end_snapshots(month, as_of=as_of)
        conn = get_db_readonly()
        try:
            niches = conn.execute(
                "SELECT DISTINCT n.slug FROM shorts_brands b JOIN niches n ON n.id=b.niche_id "
                "WHERE b.niche_id IS NOT NULL ORDER BY n.slug"
            ).fetchall()
        finally:
            conn.close()
        results = [backfill_monthly_winners(str(row[0]), month, as_of=as_of) for row in niches]
    print({"snapshot": snapshot, "niches": results}, flush=True)


if __name__ == "__main__":
    main()
