#!/usr/bin/env python3
"""Create the temporary niche outreach cohort table used by Phase A."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app.video_shorts.services.db import get_db, table_columns


TABLE = "outreach_niche_cohort"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    conn = get_db()
    try:
        before = table_columns(conn, TABLE)
        print(f"table_exists_before={'yes' if before else 'no'}")
        if not args.apply:
            print("dry_run=yes")
            return 0
        if getattr(conn, "backend_name", "") != "postgres":
            raise RuntimeError("This production migration requires Postgres.")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                id BIGSERIAL PRIMARY KEY,
                niche_slug VARCHAR NOT NULL,
                youtube_channel_id VARCHAR NOT NULL,
                autopilot_lead_id VARCHAR NOT NULL,
                source VARCHAR NOT NULL,
                snapshot_date DATE,
                niche_rank INTEGER,
                subscriber_count BIGINT,
                channel_name VARCHAR,
                created_new_lead BOOLEAN NOT NULL DEFAULT FALSE,
                email_source_type VARCHAR,
                email_source_url TEXT,
                email_note TEXT,
                email_verification VARCHAR,
                email_validation_scope VARCHAR,
                email_role VARCHAR,
                is_generic_email BOOLEAN,
                mx_valid BOOLEAN,
                enrichment_status VARCHAR,
                enrichment_attempted_at TIMESTAMPTZ,
                email_found_at TIMESTAMPTZ,
                quality_fit BOOLEAN,
                quality_score INTEGER,
                quality_reason TEXT,
                quality_gate_source VARCHAR,
                quality_checked_at TIMESTAMPTZ,
                longform_last_60d INTEGER,
                last_upload_at TIMESTAMPTZ,
                exclusion_reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
                ready BOOLEAN NOT NULL DEFAULT FALSE,
                ready_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (niche_slug, youtube_channel_id)
            )
            """
        )
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS email_note TEXT")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_lead ON {TABLE}(autopilot_lead_id)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_ready_rank ON {TABLE}(niche_slug, ready, niche_rank)")
        conn.commit()
        after = table_columns(conn, TABLE)
        if not after:
            raise RuntimeError("Cohort table was not created.")
        print(f"columns={len(after)}")
        print("migration_ok=yes")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
