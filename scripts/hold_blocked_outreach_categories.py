#!/usr/bin/env python3
"""Hold scheduled S1 in blocked categories and compact remaining S1 slots."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app import create_app
from app.video_shorts.services.db import get_db
from app.video_shorts.services.outreach_category_policy import (
    category_is_blocked,
    load_blocked_outreach_categories,
    save_blocked_outreach_categories,
)
from app.video_shorts.services.outreach_email_send import ensure_outreach_scheduled_email_schema


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            if args.apply:
                ensure_outreach_scheduled_email_schema(conn)
            blocked = load_blocked_outreach_categories(conn)
            rows = conn.execute(
                """
                SELECT DISTINCT ON (ose.id)
                       ose.id, ose.scheduled_at, sl.recipient_email,
                       COALESCE(NULLIF(dl.channel_title, ''), NULLIF(al.creator_name, ''), sl.recipient_name, sl.recipient_email),
                       COALESCE(NULLIF(dl.category, ''), dl.raw_json->>'category', dl.raw_json->>'niche', 'Uncategorized')
                FROM outreach_scheduled_emails ose
                JOIN short_share_links sl ON CAST(sl.id AS BIGINT) = CAST(ose.share_link_id AS BIGINT)
                LEFT JOIN autopilot_leads al ON CAST(al.id AS VARCHAR) = CAST(sl.autopilot_lead_id AS VARCHAR)
                LEFT JOIN discovery_leads dl
                  ON CAST(dl.autopilot_lead_id AS VARCHAR) = CAST(sl.autopilot_lead_id AS VARCHAR)
                  OR (al.youtube_channel_id IS NOT NULL AND dl.youtube_channel_id = al.youtube_channel_id)
                WHERE ose.status = 'scheduled'
                  AND COALESCE(ose.sequence_number, CASE WHEN ose.stage = 'first' THEN 1 ELSE 2 END) = 1
                ORDER BY ose.id, dl.last_discovered_at DESC NULLS LAST
                """
            ).fetchall()
            candidates = [row for row in rows if category_is_blocked(row[4], blocked)]
            original_slots = sorted(row[1] for row in rows if row[1])
            held_ids = {int(row[0]) for row in candidates}
            remaining = sorted((row for row in rows if int(row[0]) not in held_ids), key=lambda row: (row[1], row[0]))
            if args.apply:
                save_blocked_outreach_categories(conn, blocked, updated_by="blocked-category-deploy")
                for row in candidates:
                    conn.execute(
                        """
                        UPDATE outreach_scheduled_emails
                        SET status='held', held_reason=?, held_at=CURRENT_TIMESTAMP,
                            held_by='blocked-category-deploy', updated_at=CURRENT_TIMESTAMP
                        WHERE id=? AND status='scheduled'
                        """,
                        [f"blocked category: {row[4]}", row[0]],
                    )
                for row, slot in zip(remaining, original_slots):
                    conn.execute(
                        "UPDATE outreach_scheduled_emails SET scheduled_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='scheduled'",
                        [slot, row[0]],
                    )
                conn.commit()
            first_20 = conn.execute(
                """
                SELECT ose.scheduled_at, COALESCE(dl.channel_title, al.creator_name, sl.recipient_name, sl.recipient_email),
                       sl.recipient_email, COALESCE(dl.category, 'Uncategorized')
                FROM outreach_scheduled_emails ose
                JOIN short_share_links sl ON sl.id=ose.share_link_id
                LEFT JOIN autopilot_leads al ON CAST(al.id AS VARCHAR)=CAST(sl.autopilot_lead_id AS VARCHAR)
                LEFT JOIN discovery_leads dl ON CAST(dl.autopilot_lead_id AS VARCHAR)=CAST(sl.autopilot_lead_id AS VARCHAR)
                WHERE ose.status='scheduled'
                  AND COALESCE(ose.sequence_number, CASE WHEN ose.stage='first' THEN 1 ELSE 2 END)=1
                  AND (ose.scheduled_at AT TIME ZONE 'America/Los_Angeles')::date IN (DATE '2026-12-16', DATE '2026-12-17')
                ORDER BY ose.scheduled_at, ose.id LIMIT 20
                """
            ).fetchall()
            report = {
                "applied": args.apply,
                "blocked_categories": blocked,
                "scheduled_s1_before": len(rows),
                "held_count": len(candidates),
                "held_by_category": dict(Counter(str(row[4]) for row in candidates)),
                "held_leads": [{"schedule_id": row[0], "channel": row[3], "email": row[2], "category": row[4], "slot": row[1]} for row in candidates],
                "first_20_dec_16_17": [{"slot": row[0], "channel": row[1], "email": row[2], "category": row[3]} for row in first_20],
            }
            print(json.dumps(report, indent=2, default=str, ensure_ascii=False))
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
