#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import create_app
from app.video_shorts.services.db import get_db, table_columns


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            columns = table_columns(conn, "discovery_leads")
            if not columns:
                raise RuntimeError("discovery_leads table is missing")
            pending = [
                name for name in (
                    "manual_email_lookup_status", "manual_email_lookup_note", "manual_email_lookup_at"
                ) if name not in columns
            ]
            print(f"pending_columns={','.join(pending) or 'none'}")
            if not args.apply:
                print("dry_run=yes")
                return 0
            conn.execute("ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS manual_email_lookup_status VARCHAR")
            conn.execute("ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS manual_email_lookup_note TEXT")
            conn.execute("ALTER TABLE discovery_leads ADD COLUMN IF NOT EXISTS manual_email_lookup_at TIMESTAMP")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_discovery_leads_manual_email_lookup "
                "ON discovery_leads(manual_email_lookup_status)"
            )
            conn.commit()
            print("migration_ok=yes")
            return 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
