#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app.video_shorts.config import OPENAI_MODEL, _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.discovery_canonical_categories import (
    classify_discovery_channel_categories,
    ensure_canonical_discovery_categories,
)


def _json_object(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_leads(keyword_group: str, started_at: datetime) -> list[dict]:
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT d.id, d.channel_title, d.channel_description, d.raw_json
            FROM discovery_leads d
            WHERE d.icp_fit IS TRUE
              AND d.first_seen_at >= ?
              AND COALESCE(NULLIF(d.category, ''), 'Uncategorized') = 'Uncategorized'
              AND EXISTS (
                  SELECT 1
                  FROM keyword_queue q
                  WHERE q.keyword_group = ?
                    AND lower(q.keyword) = lower(COALESCE(d.matched_keyword, ''))
              )
            ORDER BY d.id
            """,
            [started_at, keyword_group],
        ).fetchall()
    finally:
        conn.close()
    leads = []
    for row in rows:
        raw = _json_object(row[3])
        leads.append(
            {
                "id": str(row[0]),
                "channel_title": str(row[1] or ""),
                "channel_description": str(row[2] or ""),
                "recent_video_titles": raw.get("recent_video_titles") or [],
            }
        )
    return leads


def main() -> int:
    parser = argparse.ArgumentParser(description="Classify discovery leads from channel content into canonical categories.")
    parser.add_argument("--keyword-group", default="functional_integrative")
    parser.add_argument("--started-at", default="2026-12-12T09:00:00+00:00")
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    started_at = datetime.fromisoformat(args.started_at)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    leads = _load_leads(args.keyword_group, started_at)
    assignments: dict[str, dict[str, str]] = {}
    errors: list[dict[str, str]] = []
    batch_size = max(1, min(args.batch_size, 50))
    for offset in range(0, len(leads), batch_size):
        batch = leads[offset : offset + batch_size]
        try:
            results = classify_discovery_channel_categories(
                _openai_client,
                model=OPENAI_MODEL,
                channels=batch,
            )
            assignments.update(results)
            for lead in batch:
                if lead["id"] not in results:
                    errors.append({"id": lead["id"], "channel": lead["channel_title"], "error": "missing_assignment"})
        except Exception as exc:
            for lead in batch:
                errors.append({"id": lead["id"], "channel": lead["channel_title"], "error": str(exc)[:500]})
        print(f"classified {min(offset + len(batch), len(leads))}/{len(leads)}", flush=True)
    if args.apply and assignments:
        conn = get_db()
        try:
            ensure_canonical_discovery_categories(conn)
            for lead_id, result in assignments.items():
                category = result["category"]
                conn.execute(
                    """
                    UPDATE discovery_leads
                    SET category = ?,
                        raw_json = jsonb_set(
                            jsonb_set(COALESCE(raw_json, '{}'::jsonb), '{canonical_category}', to_jsonb(?::text), true),
                            '{canonical_category_reason}', to_jsonb(?::text), true
                        )
                    WHERE id = ?
                    """,
                    [category, category, result["reason"], lead_id],
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    counts: dict[str, int] = {}
    for result in assignments.values():
        category = result["category"]
        counts[category] = counts.get(category, 0) + 1
    print(json.dumps({
        "keyword_group": args.keyword_group,
        "started_at": started_at.isoformat(),
        "apply": args.apply,
        "eligible": len(leads),
        "classified": len(assignments),
        "category_counts": dict(sorted(counts.items())),
        "errors": errors,
    }, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
