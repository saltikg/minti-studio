#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app.video_shorts.services.db import get_db
from app.video_shorts.services.discovery_keyword_metrics import (
    ensure_discovery_keyword_unique_results,
    load_discovery_keyword_metrics,
)


KEYWORD_GROUP = "functional_integrative"
KEYWORDS = [
    "naturopathic doctor autoimmune",
    "functional medicine doctor perimenopause",
    "naturopathic doctor perimenopause",
    "naturopathic doctor menopause",
    "functional medicine doctor lyme disease",
    "naturopathic doctor lyme disease",
    "naturopathic doctor mold toxicity",
    "functional medicine doctor cortisol",
    "naturopathic doctor cortisol",
    "functional medicine doctor GLP-1",
    "naturopathic doctor GLP-1",
    "functional medicine doctor nervous system",
    "naturopathic doctor nervous system",
    "functional medicine doctor diabetes",
    "naturopathic doctor diabetes",
    "functional medicine doctor Hashimoto's",
    "functional medicine doctor thyroid labs",
    "functional medicine doctor peptides",
    "naturopathic doctor peptides",
    "naturopathic doctor inflammation",
    "naturopathic doctor anxiety",
    "functional medicine doctor depression",
    "naturopathic doctor brain fog",
    "naturopathic doctor insulin resistance",
    "functional medicine doctor bloating",
    "naturopathic doctor bloating",
    "functional medicine doctor hair loss",
    "naturopathic doctor hair loss",
    "functional medicine doctor fatty liver",
    "naturopathic doctor fatty liver",
    "functional medicine doctor gut parasites",
    "functional medicine doctor long covid",
    "functional medicine doctor anemia",
    "functional medicine doctor heart disease",
    "functional medicine doctor sleep",
    "functional medicine doctor insomnia",
    "functional medicine doctor fibromyalgia",
    "functional medicine doctor ibs",
]


def _normalized(value: object) -> str:
    return " ".join(str(value or "").strip().split()).casefold()


def _report(conn, *, inserted: list[str], skipped: list[str], applied: bool) -> dict:
    group_rows = conn.execute(
        """
        SELECT COALESCE(keyword_group, '(ungrouped)'), COUNT(*)
        FROM keyword_queue
        WHERE status='queued'
        GROUP BY keyword_group
        ORDER BY COALESCE(keyword_group, '(ungrouped)')
        """
    ).fetchall()
    pick_rows = conn.execute(
        """
        SELECT keyword, keyword_group, priority
        FROM keyword_queue
        WHERE status='queued' AND source='manual'
        ORDER BY priority DESC, created_at ASC NULLS LAST, id ASC
        LIMIT 10
        """
    ).fetchall()
    _metrics, summaries = load_discovery_keyword_metrics(conn)
    summary = next((item for item in summaries if item["keyword_group"] == KEYWORD_GROUP), None)
    return {
        "applied": applied,
        "requested_count": len(KEYWORDS),
        "inserted_count": len(inserted),
        "inserted": inserted,
        "skipped_count": len(skipped),
        "skipped_duplicates": skipped,
        "queue_totals_by_group": {str(row[0]): int(row[1]) for row in group_rows},
        "first_10_pick_order": [
            {"keyword": str(row[0]), "keyword_group": str(row[1] or ""), "priority": int(row[2] or 0)}
            for row in pick_rows
        ],
        "functional_integrative_saturation": summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Load approved title-mined Sprint 1 keywords.")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    conn = get_db()
    try:
        if args.apply:
            ensure_discovery_keyword_unique_results(conn)
        existing = {
            _normalized(row[0])
            for row in conn.execute("SELECT keyword FROM keyword_queue").fetchall()
            if _normalized(row[0])
        }
        inserted: list[str] = []
        skipped: list[str] = []
        base_time = datetime.now(timezone.utc).replace(tzinfo=None)
        for position, raw_keyword in enumerate(KEYWORDS):
            keyword = " ".join(raw_keyword.strip().split())
            normalized = _normalized(keyword)
            if normalized in existing:
                skipped.append(keyword)
                continue
            if args.apply:
                conn.execute(
                    """
                    INSERT INTO keyword_queue (
                        keyword, source, status, keyword_group, priority, created_at, updated_at
                    ) VALUES (?, 'manual', 'queued', ?, 10, ?, CURRENT_TIMESTAMP)
                    """,
                    [keyword, KEYWORD_GROUP, base_time + timedelta(microseconds=position)],
                )
            existing.add(normalized)
            inserted.append(keyword)
        report = _report(conn, inserted=inserted, skipped=skipped, applied=args.apply)
        if args.apply:
            conn.commit()
        else:
            conn.rollback()
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
