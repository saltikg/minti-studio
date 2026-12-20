#!/usr/bin/env python3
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

from app.video_shorts.config import _openai_client
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.discovery_canonical_categories import (
    CONTENT_CATEGORY_MODEL,
    canonical_category_name,
    classify_discovery_channel_categories,
    ensure_content_category_schema,
    estimated_content_category_cost,
    load_active_content_categories,
)
from app.video_shorts.services.discovery_email_priority import refresh_enrichment_priorities


def _load_ready_pool(*, refresh: bool = False) -> list[dict]:
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT d.id, d.channel_title, d.channel_description, d.raw_json, d.category
            FROM discovery_leads d
            WHERE d.icp_fit IS TRUE
              AND COALESCE(d.creator_email, '') <> ''
              AND COALESCE(CAST(d.autopilot_lead_id AS VARCHAR), '') = ''
              AND COALESCE(d.status, '') NOT IN ('already_lead', 'dismissed')
              AND COALESCE(d.is_blocklisted, false) = false
              AND (? OR COALESCE(NULLIF(d.content_category, ''), '') = '')
              AND NOT EXISTS (
                  SELECT 1 FROM autopilot_leads al
                  WHERE al.youtube_channel_id = d.youtube_channel_id
              )
            ORDER BY d.id
            """,
            [bool(refresh)],
        ).fetchall()
    finally:
        conn.close()
    leads = []
    for row in rows:
        raw = row[3] if isinstance(row[3], dict) else json.loads(str(row[3] or "{}"))
        leads.append({
            "id": str(row[0]),
            "channel_title": str(row[1] or ""),
            "channel_description": str(row[2] or ""),
            "recent_video_titles": raw.get("recent_video_titles") or [],
            "keyword_category": str(row[4] or ""),
        })
    return leads


def main() -> int:
    parser = argparse.ArgumentParser(description="Classify only the current promotable discovery pool.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--budget-usd", type=float, default=1.0)
    parser.add_argument("--refresh", action="store_true", help="Reclassify the current ready pool even when already classified.")
    args = parser.parse_args()
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    conn = get_db()
    try:
        ensure_content_category_schema(conn)
        categories = load_active_content_categories(conn)
        conn.commit()
    finally:
        conn.close()
    leads = _load_ready_pool(refresh=args.refresh)
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    summary = {
        "eligible": len(leads),
        "classified": 0,
        "changed_category": 0,
        "commercial_or_org": 0,
        "errors": 0,
        "examples": [],
        "applied": bool(args.apply),
        "budget_stopped": False,
    }
    batch_size = max(1, min(int(args.batch_size), 50))
    for offset in range(0, len(leads), batch_size):
        cost_before = estimated_content_category_cost(**usage)
        if cost_before >= args.budget_usd:
            break
        batch = leads[offset : offset + batch_size]
        error = ""
        try:
            results = classify_discovery_channel_categories(
                _openai_client,
                model=CONTENT_CATEGORY_MODEL,
                channels=batch,
                categories=categories,
                usage=usage,
            )
        except Exception as exc:
            results = {}
            error = str(exc or exc.__class__.__name__)[:1000]
        conn = get_db()
        try:
            for lead in batch:
                result = results.get(lead["id"])
                if not result:
                    summary["errors"] += 1
                    if args.apply:
                        conn.execute(
                            """
                            UPDATE discovery_leads
                            SET content_category_classification_error = ?
                            WHERE id = ?
                            """,
                            [error or "classifier returned no valid assignment", int(lead["id"])],
                        )
                    continue
                summary["classified"] += 1
                changed = (
                    result["category"].casefold()
                    != canonical_category_name(lead["keyword_category"]).casefold()
                )
                summary["changed_category"] += int(changed)
                summary["commercial_or_org"] += int(bool(result["commercial_or_org"]))
                if len(summary["examples"]) < 20 and (changed or result["commercial_or_org"]):
                    summary["examples"].append({
                        "id": int(lead["id"]),
                        "channel": lead["channel_title"],
                        "keyword_category": lead["keyword_category"],
                        "content_category": result["category"],
                        "commercial_or_org": bool(result["commercial_or_org"]),
                        "commercial_reason": result["commercial_reason"],
                    })
                if args.apply:
                    conn.execute(
                        """
                        UPDATE discovery_leads
                        SET content_category = ?, commercial_or_org = ?,
                            commercial_or_org_reason = ?,
                            content_category_classification_error = NULL,
                            content_category_classified_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        [
                            result["category"], bool(result["commercial_or_org"]),
                            result["commercial_reason"], int(lead["id"]),
                        ],
                    )
            if args.apply:
                refresh_enrichment_priorities(conn)
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        if estimated_content_category_cost(**usage) > args.budget_usd:
            summary["budget_stopped"] = True
            break
    summary["prompt_tokens"] = usage["prompt_tokens"]
    summary["completion_tokens"] = usage["completion_tokens"]
    summary["estimated_cost_usd"] = round(estimated_content_category_cost(**usage), 6)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
