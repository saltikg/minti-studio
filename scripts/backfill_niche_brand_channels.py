#!/usr/bin/env python3
"""Backfill brand_channel for current niche members without changing approvals."""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from app import create_app
from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.niche_judges import MODEL_A, _judge, _youtube_get


PROMPT = (
    "Classify whether this YouTube channel itself is presented as a product, app, program, clinic, "
    "course, or company brand rather than a person-led creator. A person-led creator who sells a "
    "program, book, course, clinic service, or coaching on the side is NOT a brand channel. Use the "
    "channel name and description as primary evidence; visuals are supporting evidence. Return JSON "
    "only: {\"brand_channel\":true|false,\"reason\":\"one concise evidence line\"}."
)


def _classify(item: dict) -> dict:
    payload, cost = _judge(MODEL_A, PROMPT, item, max_tokens=220)
    return {
        "channel_id": item["channel_id"],
        "brand_channel": payload.get("brand_channel") is True,
        "reason": " ".join(str(payload.get("reason") or "").split())[:600],
        "cost_usd": cost,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        conn = get_db_readonly()
        try:
            members = conn.execute(
                """SELECT DISTINCT nc.youtube_channel_id,nc.title
                     FROM niche_channels nc
                    WHERE nc.snapshot_date=(SELECT MAX(newer.snapshot_date) FROM niche_channels newer
                                             WHERE newer.niche_id=nc.niche_id)
                      AND COALESCE(nc.admin_exclude,FALSE)=FALSE
                      AND (COALESCE(nc.approval_status,'approved')='approved'
                           OR (nc.approval_status='pending' AND nc.audit_status IN ('passed','unsure')))
                    ORDER BY nc.youtube_channel_id"""
            ).fetchall()
            visuals = {}
            for channel_id, visual_json in conn.execute(
                """SELECT DISTINCT ON (youtube_channel_id) youtube_channel_id,visual_evidence_json
                     FROM niche_channel_judgments
                    WHERE youtube_channel_id IS NOT NULL
                    ORDER BY youtube_channel_id,created_at DESC,id DESC"""
            ).fetchall():
                visuals[str(channel_id)] = (
                    visual_json if isinstance(visual_json, dict) else json.loads(visual_json or "{}")
                )
        finally:
            conn.close()

        details = {}
        session = requests.Session()
        try:
            ids = [str(row[0]) for row in members]
            for offset in range(0, len(ids), 50):
                batch = ids[offset:offset + 50]
                page = _youtube_get(
                    session, "channels.list", "channels",
                    {"part": "snippet", "id": ",".join(batch), "maxResults": 50},
                )
                for channel in page.get("items") or []:
                    snippet = channel.get("snippet") or {}
                    details[str(channel.get("id") or "")] = {
                        "name": str(snippet.get("title") or ""),
                        "description": str(snippet.get("description") or "")[:5000],
                    }
        finally:
            session.close()

        inputs = []
        for channel_id, fallback_name in members:
            channel_id = str(channel_id)
            detail = details.get(channel_id) or {}
            inputs.append({
                "channel_id": channel_id,
                "name": detail.get("name") or str(fallback_name or channel_id),
                "description": detail.get("description") or "",
                "visual_evidence": visuals.get(channel_id) or {},
            })

        results = []
        errors = []
        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="brand-channel-backfill") as executor:
            futures = {executor.submit(_classify, item): item for item in inputs}
            for future in as_completed(futures):
                item = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:
                    errors.append({"channel_id": item["channel_id"], "error": str(exc)[:300]})

        if args.apply and results:
            conn = get_db()
            try:
                for result in results:
                    conn.execute(
                        """UPDATE niche_channels SET brand_channel=?,brand_channel_reason=?,
                                  updated_at=CURRENT_TIMESTAMP
                            WHERE youtube_channel_id=?""",
                        [result["brand_channel"], result["reason"] or None, result["channel_id"]],
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        conn = get_db_readonly()
        try:
            approved_flagged = conn.execute(
                """SELECT n.id,n.name,nc.youtube_channel_id,nc.title,nc.brand_channel_reason
                     FROM niche_channels nc JOIN niches n ON n.id=nc.niche_id
                    WHERE nc.snapshot_date=(SELECT MAX(newer.snapshot_date) FROM niche_channels newer
                                             WHERE newer.niche_id=nc.niche_id)
                      AND nc.approval_status='approved' AND COALESCE(nc.admin_exclude,FALSE)=FALSE
                      AND COALESCE(nc.brand_channel,FALSE)=TRUE
                    ORDER BY lower(n.name),lower(nc.title)"""
            ).fetchall() if args.apply else []
        finally:
            conn.close()
        print(json.dumps({
            "applied": args.apply, "channels": len(inputs), "classified": len(results),
            "flagged": sum(item["brand_channel"] for item in results),
            "cost_usd": sum(float(item["cost_usd"] or 0) for item in results),
            "errors": errors,
            "approved_flagged": [
                {"niche_id": row[0], "niche": row[1], "channel_id": row[2],
                 "channel": row[3], "reason": row[4]} for row in approved_flagged
            ],
        }, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
