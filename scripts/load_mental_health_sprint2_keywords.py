#!/usr/bin/env python3
"""Load the ordered mental-health Sprint 2 queue and refresh enrichment priority."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app import create_app
from app.video_shorts.services.db import get_db
from app.video_shorts.services.discovery_email_priority import refresh_enrichment_priorities


KEYWORDS = [
    "therapist anxiety", "psychiatrist anxiety", "psychologist anxiety",
    "therapist burnout", "psychologist burnout", "therapist ocd",
    "psychiatrist ocd", "psychologist ocd", "therapist narcissistic abuse",
    "psychologist narcissistic abuse", "therapist trauma", "psychiatrist trauma",
    "psychologist trauma", "therapist grief", "psychologist grief",
    "therapist panic attacks", "psychiatrist panic attacks", "psychologist panic attacks",
    "therapist adhd", "psychiatrist adhd", "psychologist adhd",
    "therapist emotional regulation", "psychologist emotional regulation",
    "therapist avoidant attachment", "psychologist avoidant attachment",
    "therapist cognitive behavioral therapy", "therapist depression", "therapist emdr",
    "therapist loneliness", "therapist overthinking", "therapist people pleasing",
    "therapist perfectionism", "therapist addiction", "therapist anxious attachment",
    "therapist attachment styles", "therapist autism", "therapist bipolar disorder",
    "therapist childhood trauma", "therapist hypervigilance", "therapist insomnia",
    "therapist post-traumatic stress disorder", "therapist psychosis", "therapist self-trust",
    "therapist social anxiety", "therapist trauma bond",
    "therapist acceptance and commitment therapy", "therapist adhd in women",
    "therapist adult autism diagnosis", "therapist anger management", "therapist anhedonia",
    "therapist audhd", "therapist binge eating", "therapist breakup recovery",
    "therapist chronic stress", "therapist codependency",
    "therapist dialectical behavior therapy", "therapist divorce",
    "therapist emotional suppression", "therapist emotional triggers",
    "therapist exposure response prevention", "therapist family conflict",
    "therapist generational trauma", "therapist health anxiety",
    "therapist impostor syndrome", "therapist internal family systems therapy",
    "therapist intrusive thoughts", "therapist mental load",
]


def _pending_counts(conn) -> dict[str, int]:
    row = conn.execute(
        """
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE COALESCE(email_enrichment_excluded, false)=false),
               COUNT(*) FILTER (WHERE COALESCE(email_enrichment_excluded, false)=true)
        FROM discovery_leads
        WHERE COALESCE(creator_email, '')=''
          AND status IN ('icp_qualified', 'email_failed', 'email_enriching')
        """
    ).fetchone()
    return {"total": int(row[0] or 0), "eligible": int(row[1] or 0), "skipped": int(row[2] or 0)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        conn = get_db()
        inserted: list[str] = []
        skipped: list[str] = []
        try:
            before = _pending_counts(conn)
            existing = {
                " ".join(str(row[0] or "").strip().casefold().split())
                for row in conn.execute("SELECT keyword FROM keyword_queue").fetchall()
            }
            for keyword in KEYWORDS:
                normalized = " ".join(keyword.strip().casefold().split())
                if normalized in existing:
                    skipped.append(keyword)
                    continue
                inserted.append(keyword)
                existing.add(normalized)
                if args.apply:
                    conn.execute(
                        """
                        INSERT INTO keyword_queue
                            (keyword, source, status, priority, keyword_group, created_at, updated_at)
                        VALUES (?, 'manual', 'queued', 20, 'mental_health', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                        """,
                        [keyword],
                    )
            priority_counts = refresh_enrichment_priorities(conn)
            after = _pending_counts(conn)
            if args.apply:
                conn.commit()
            else:
                conn.rollback()
            totals = conn.execute(
                """
                SELECT COALESCE(keyword_group, ''), status, COUNT(*)
                FROM keyword_queue GROUP BY keyword_group, status
                ORDER BY keyword_group, status
                """
            ).fetchall()
            pick_order = conn.execute(
                """
                SELECT keyword, keyword_group, priority
                FROM keyword_queue
                WHERE status='queued'
                ORDER BY priority DESC, created_at ASC NULLS LAST, id ASC
                LIMIT 10
                """
            ).fetchall()
            first_20 = conn.execute(
                """
                SELECT id, channel_title, category, matched_keyword,
                       email_enrichment_priority, first_seen_at
                FROM discovery_leads
                WHERE COALESCE(creator_email, '')=''
                  AND status IN ('icp_qualified', 'email_failed', 'email_enriching')
                  AND COALESCE(email_enrichment_excluded, false)=false
                ORDER BY COALESCE(email_enrichment_priority, 2),
                         first_seen_at ASC NULLS LAST, id ASC
                LIMIT 20
                """
            ).fetchall()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    print(json.dumps({
        "applied": args.apply,
        "requested": len(KEYWORDS),
        "inserted_count": len(inserted),
        "skipped_count": len(skipped),
        "skipped": skipped,
        "awaiting_before": before,
        "awaiting_after": after,
        "priority_counts": priority_counts,
        "queue_totals": [{"group": row[0], "status": row[1], "count": row[2]} for row in totals],
        "first_10_pick_order": [{"keyword": row[0], "group": row[1], "priority": row[2]} for row in pick_order],
        "first_20_enrichment": [
            {"id": row[0], "channel": row[1], "category": row[2], "keyword": row[3],
             "priority": row[4], "first_seen_at": row[5]}
            for row in first_20
        ],
    }, default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
