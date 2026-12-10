#!/usr/bin/env python3
from __future__ import annotations

from app import create_app
from app.video_shorts.services.db import get_db
from app.video_shorts.services.discovery_hunter import ensure_hunter_schema


def main() -> None:
    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            ensure_hunter_schema(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    print("DISCOVERY_HUNTER_SCHEMA_OK")


if __name__ == "__main__":
    main()
