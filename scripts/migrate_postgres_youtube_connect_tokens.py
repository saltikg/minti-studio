#!/usr/bin/env python3
"""Add purpose-bound YouTube-connect fields to onboarding magic links."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app.video_shorts.services.db import get_db, table_columns


REQUIRED_COLUMNS = {"autopilot_lead_id", "purpose", "landing"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Apply the migration.")
    args = parser.parse_args()
    conn = get_db()
    try:
        if getattr(conn, "backend_name", "") != "postgres":
            raise RuntimeError("This migration must run against Postgres.")
        before = table_columns(conn, "onboarding_magic_links")
        print("columns_before=" + ",".join(sorted(REQUIRED_COLUMNS.intersection(before))))
        if not args.apply:
            print("dry_run=yes")
            return 0
        conn.execute(
            """
            ALTER TABLE onboarding_magic_links
                ADD COLUMN IF NOT EXISTS autopilot_lead_id VARCHAR,
                ADD COLUMN IF NOT EXISTS purpose VARCHAR,
                ADD COLUMN IF NOT EXISTS landing VARCHAR
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_onboarding_magic_links_lead_purpose
            ON onboarding_magic_links(autopilot_lead_id, purpose)
            """
        )
        conn.commit()
        after = table_columns(conn, "onboarding_magic_links")
        missing = REQUIRED_COLUMNS.difference(after)
        if missing:
            raise RuntimeError(f"Migration verification failed; missing columns: {sorted(missing)}")
        print("columns_after=" + ",".join(sorted(REQUIRED_COLUMNS)))
        print("migration_ok=yes")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
