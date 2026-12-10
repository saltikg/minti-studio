#!/usr/bin/env python3
from __future__ import annotations

import json

from app import create_app
from app.video_shorts.services.db import get_db
from app.video_shorts.services.discovery_email_lookup import refresh_email_lookup_dashboard_cache
from app.video_shorts.services.discovery_hunter import run_hunter_backfill


def main() -> None:
    app = create_app()
    with app.app_context():
        result = run_hunter_backfill()
        conn = get_db()
        try:
            refresh_email_lookup_dashboard_cache(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
