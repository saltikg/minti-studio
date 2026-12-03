#!/usr/bin/env python3
"""Import, enrich, quality-check, and report a niche cohort without sending."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from app import create_app
from app.video_shorts.routes.api import _classify_lead_discovery_icp
from app.video_shorts.services.db import get_db
from app.video_shorts.services.niche_outreach_phase_a import (
    DEFAULT_NICHE_SLUG,
    apply_quality_evidence,
    build_phase_a_report,
    enrich_missing_public_emails,
    import_niche_pool,
    ranked_niche_pool,
    refresh_exclusions_and_ready,
    sync_existing_discovery_evidence,
)
from app.video_shorts.services.outreach_email_send import outreach_daily_new_cap
from scripts.research.niche_women_hormones import (
    QuotaBudget,
    fetch_channel_metadata,
    fetch_uploads,
    fetch_video_details,
)


def _iso(value):
    return value.isoformat().replace("+00:00", "Z") if value else None


def collect_activity_evidence(conn, niche_slug: str) -> dict[str, dict]:
    _niche, pool = ranked_niche_pool(conn, niche_slug)
    # The YouTube scan is network-bound; close the read transaction before it
    # so production's idle-in-transaction timeout cannot drop the connection.
    conn.commit()
    ids = [str(row.get("youtube_channel_id") or "").strip() for row in pool]
    cache = ROOT / "data" / "research" / "niche_outreach_phase_a" / niche_slug
    session = requests.Session()
    session.headers.update({"User-Agent": "minti-studio-niche-phase-a/1.0"})
    quota = QuotaBudget(search_limit=0, other_limit=3000)
    metadata, statuses = fetch_channel_metadata(session, quota, ids, cache)
    cutoff = datetime.now(timezone.utc) - timedelta(days=60)
    uploads, titles = fetch_uploads(session, quota, metadata, cutoff, cache, show_progress=True)
    details = fetch_video_details(session, quota, uploads, cache)
    pool_by_id = {str(row.get("youtube_channel_id") or "").strip(): row for row in pool}
    evidence = {}
    for channel_id in ids:
        channel = metadata.get(channel_id) or {}
        channel_uploads = uploads.get(channel_id) or []
        longform = 0
        shorts_15d = 0
        last_upload = None
        for upload in channel_uploads:
            published = upload.get("published_at")
            if published and (last_upload is None or published > last_upload):
                last_upload = published
            duration = (details.get(str(upload.get("video_id") or "")) or {}).get("duration_seconds")
            if duration is not None and duration > 180:
                longform += 1
            elif duration is not None and published and published >= datetime.now(timezone.utc) - timedelta(days=15):
                shorts_15d += 1
        pool_row = pool_by_id.get(channel_id) or {}
        evidence[channel_id] = {
            "channel_id": channel_id,
            "channel_title": channel.get("title") or pool_row.get("title"),
            "channel_description": channel.get("description") or "",
            "subscriber_count": channel.get("subscriber_count") or pool_row.get("subscriber_count"),
            "longform_last_60d": longform,
            "shorts_last_15d": shorts_15d,
            "last_upload_at": _iso(last_upload),
            "recent_video_titles": titles.get(channel_id) or [],
            "youtube_status": statuses.get(channel_id) or "unknown",
        }
    print(json.dumps({"activity_channels": len(evidence), "youtube_units": quota.other_units}), flush=True)
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Apply Phase-A writes. Without this flag, stop after validation.")
    parser.add_argument("--niche", default=DEFAULT_NICHE_SLUG)
    parser.add_argument("--skip-enrichment", action="store_true")
    parser.add_argument("--skip-quality", action="store_true")
    parser.add_argument("--enrichment-timeout", type=int, default=600)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not args.apply:
        print("dry_run=yes")
        return 0
    app = create_app()
    with app.app_context():
        conn = get_db()
        try:
            imported = import_niche_pool(conn, args.niche)
            synced = sync_existing_discovery_evidence(conn, args.niche)
            exclusions_before = refresh_exclusions_and_ready(conn, args.niche)
            conn.commit()
            print(json.dumps({"import": imported, "sync": synced, "exclusions_before": exclusions_before}, sort_keys=True), flush=True)
            if not args.skip_quality:
                evidence = collect_activity_evidence(conn, args.niche)
                quality = apply_quality_evidence(
                    conn,
                    niche_slug=args.niche,
                    evidence=evidence,
                    classify_missing=lambda row: _classify_lead_discovery_icp(
                        "Women's Hormones & Midlife Health", row
                    ),
                )
                conn.commit()
                print(json.dumps({"quality": quality}, sort_keys=True), flush=True)
            if not args.skip_enrichment:
                enriched = enrich_missing_public_emails(
                    conn,
                    niche_slug=args.niche,
                    timeout_seconds=max(60, args.enrichment_timeout),
                )
                print(json.dumps({"enrichment": enriched}, sort_keys=True), flush=True)
            final = refresh_exclusions_and_ready(conn, args.niche)
            conn.commit()
            print(json.dumps({"final": final}, sort_keys=True), flush=True)
            report = build_phase_a_report(conn, niche_slug=args.niche, daily_new_cap=outreach_daily_new_cap())
            if args.report:
                args.report.parent.mkdir(parents=True, exist_ok=True)
                args.report.write_text(report, encoding="utf-8")
                print(f"report={args.report}")
            else:
                print(report)
            return 0
        except Exception:
            try:
                conn.rollback()
            except Exception:
                # The original exception is more useful when PostgreSQL has
                # already closed a timed-out connection.
                pass
            raise
        finally:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
