#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dotenv import load_dotenv

load_dotenv(REPO_ROOT / ".env")

from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_admin_seeds import classify_niche_focus
from app.video_shorts.services.niche_definitions import load_niche_definition


CATEGORY = "Women's Hormones & Midlife Health"
NICHE_SLUG = "menopause_hormones"
TARGET_FOCUS = "hormones_midlife_health"


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _titles(raw_json: Any) -> list[dict[str, str]]:
    values = _json_object(raw_json).get("recent_video_titles") or []
    if not isinstance(values, list):
        return []
    return [
        {"title": " ".join(str(value or "").split()), "format": "long"}
        for value in values[:15]
        if str(value or "").strip()
    ]


def _load_inputs() -> tuple[dict[str, Any], list[dict[str, str]], list[tuple[Any, ...]]]:
    conn = get_db_readonly()
    try:
        definition = load_niche_definition(conn, slug=NICHE_SLUG)
        if not definition:
            raise RuntimeError("Menopause niche definition was not found.")
        precedents = [
            {
                "channel": str(row[0] or ""),
                "decision": "exclude" if row[1] else "include",
                "reason": str(row[2] or ""),
            }
            for row in conn.execute(
                """
                SELECT title, admin_exclude, exclude_reason
                FROM niche_channels nc
                JOIN niches n ON n.id=nc.niche_id
                WHERE n.slug=? AND (COALESCE(admin_exclude,FALSE) OR COALESCE(admin_include,FALSE))
                ORDER BY updated_at DESC NULLS LAST
                LIMIT 20
                """,
                [NICHE_SLUG],
            ).fetchall()
        ]
        rows = conn.execute(
            """
            WITH category AS (
                SELECT id, name FROM discovery_categories
                WHERE lower(name)=lower(?) LIMIT 1
            )
            SELECT d.id, d.youtube_channel_id, d.channel_title,
                   d.channel_description, d.raw_json, d.matched_keyword,
                   COALESCE(d.category_topic_admin_override,FALSE)
            FROM discovery_leads d
            CROSS JOIN category c
            WHERE lower(COALESCE(d.category,d.raw_json->>'category',d.raw_json->>'niche',''))=lower(c.name)
               OR EXISTS (
                    SELECT 1 FROM keyword_queue q
                    WHERE q.category_id=c.id
                      AND lower(q.keyword)=lower(COALESCE(d.matched_keyword,''))
               )
            ORDER BY lower(d.channel_title), d.id
            """,
            [CATEGORY],
        ).fetchall()
        return definition, precedents, rows
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply the menopause discovery topic gate.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    definition, precedents, rows = _load_inputs()
    kept: list[str] = []
    moved: list[str] = []
    errors: list[dict[str, str]] = []
    for index, row in enumerate(rows, start=1):
        lead_id, channel_id, channel_title, description, raw_json, keyword, admin_override = row
        name = str(channel_title or channel_id or lead_id)
        title_inputs = _titles(raw_json)
        try:
            if admin_override:
                if not args.dry_run:
                    conn = get_db()
                    try:
                        conn.execute(
                            """
                            UPDATE discovery_leads
                            SET category_topic_status='kept', category_topic_tag='', category=?,
                                category_topic_reason='Admin override: keep in menopause category.',
                                category_topic_checked_at=CURRENT_TIMESTAMP
                            WHERE id=?
                            """,
                            [CATEGORY, lead_id],
                        )
                        conn.commit()
                    finally:
                        conn.close()
                kept.append(name)
                print(f"[{index}/{len(rows)}] {name} (admin override)", flush=True)
                continue
            result, _response = classify_niche_focus(
                definition=definition,
                channel_title=name,
                channel_description=str(description or ""),
                titles=title_inputs,
                admin_decisions=precedents,
            )
            focus = str(result.get("primary_focus") or "other")
            is_kept = focus == TARGET_FOCUS
            if args.dry_run:
                (kept if is_kept else moved).append(name)
            else:
                conn = get_db()
                try:
                    conn.execute(
                        """
                        UPDATE discovery_leads
                        SET primary_focus=?, category_topic_status=?, category_topic_reason=?,
                            category_topic_tag=?, category=?, category_topic_checked_at=CURRENT_TIMESTAMP
                        WHERE id=?
                        """,
                        [
                            focus,
                            "kept" if is_kept else "off_topic",
                            str(result.get("reason") or "")[:500],
                            "" if is_kept else "off_topic_for_category",
                            CATEGORY if is_kept else "",
                            lead_id,
                        ],
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
                (kept if is_kept else moved).append(name)
        except Exception as exc:
            errors.append({"channel": name, "error": str(exc)[:500]})
        print(f"[{index}/{len(rows)}] {name}", flush=True)
    print(json.dumps({
        "category": CATEGORY,
        "dry_run": args.dry_run,
        "total": len(rows),
        "kept_count": len(kept),
        "moved_out_count": len(moved),
        "kept": kept,
        "moved_out": moved,
        "errors": errors,
    }, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
