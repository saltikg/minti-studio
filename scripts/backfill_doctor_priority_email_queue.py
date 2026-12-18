#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import time
from typing import Any

from app import create_app
from app.video_shorts.services.apify_enrich import apify_trakk_enrich
from app.video_shorts.services.db import get_db
from app.video_shorts.services.discovery_email_enrichment import (
    ENRICHMENT_TIMEOUT_SECONDS,
    _channel_url,
    _mark_enriched,
    _result_key,
    _short_error,
)
from app.video_shorts.services.discovery_email_priority import (
    TIER_EXCLUDED,
    refresh_enrichment_priorities,
)
from app.video_shorts.services.discovery_hunter import run_hunter_for_lead
from app.video_shorts.services.discovery_promote_queue import store_outreach_first_name_if_needed


BACKFILL_TABLE = "discovery_email_doctor_backfill"
RUN_TABLE = "discovery_email_doctor_backfill_runs"
MAX_SPEND_USD = 10.0
CONSERVATIVE_FAILED_RUN_COST_PER_CHANNEL = 0.01


def ensure_schema(conn) -> None:
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {BACKFILL_TABLE} (
            lead_id BIGINT PRIMARY KEY,
            tier INTEGER NOT NULL,
            icp_fit BOOLEAN NOT NULL DEFAULT false,
            last_discovered_at TIMESTAMP,
            status VARCHAR NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0,
            email_found BOOLEAN NOT NULL DEFAULT false,
            hunter_status VARCHAR,
            last_error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMP
        )
        """
    )
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {RUN_TABLE} (
            id BIGSERIAL PRIMARY KEY,
            apify_run_id VARCHAR,
            tier INTEGER,
            channels INTEGER NOT NULL,
            emails_found INTEGER NOT NULL DEFAULT 0,
            actual_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
            budget_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
            status VARCHAR NOT NULL,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def seed_current_queue(conn) -> dict[str, int]:
    counts = refresh_enrichment_priorities(conn)
    ensure_schema(conn)
    conn.execute(
        f"""
        INSERT INTO {BACKFILL_TABLE}
            (lead_id, tier, icp_fit, last_discovered_at, status)
        SELECT id, COALESCE(email_enrichment_priority, 2), COALESCE(icp_fit, false),
               last_discovered_at, 'queued'
        FROM discovery_leads
        WHERE status IN ('icp_qualified', 'email_failed')
          AND COALESCE(creator_email, '')=''
          AND COALESCE(email_enrichment_excluded, false)=false
        ON CONFLICT (lead_id) DO NOTHING
        """
    )
    conn.execute(
        f"UPDATE {BACKFILL_TABLE} SET status='queued', updated_at=CURRENT_TIMESTAMP WHERE status='processing'"
    )
    conn.execute(
        f"""
        UPDATE discovery_leads d
        SET status='email_enriching'
        FROM {BACKFILL_TABLE} b
        WHERE d.id=b.lead_id AND b.status='queued' AND COALESCE(d.creator_email,'')=''
        """
    )
    return counts


def status(conn) -> dict[str, Any]:
    ensure_schema(conn)
    rows = conn.execute(
        f"""
        SELECT tier, status, COUNT(*),
               COUNT(*) FILTER (WHERE email_found IS TRUE)
        FROM {BACKFILL_TABLE}
        GROUP BY tier, status
        ORDER BY tier, status
        """
    ).fetchall()
    run = conn.execute(
        f"""
        SELECT COALESCE(SUM(channels),0), COALESCE(SUM(emails_found),0),
               COALESCE(SUM(actual_cost_usd),0), COALESCE(SUM(budget_cost_usd),0),
               COUNT(*)
        FROM {RUN_TABLE}
        """
    ).fetchone()
    unique = conn.execute(
        f"""
        SELECT COUNT(*) FILTER (WHERE status='completed'),
               COUNT(*) FILTER (WHERE status='completed' AND email_found IS TRUE),
               COUNT(*) FILTER (WHERE status IN ('queued','processing'))
        FROM {BACKFILL_TABLE}
        """
    ).fetchone()
    tiers = conn.execute(
        f"""
        SELECT tier, COUNT(*),
               COUNT(*) FILTER (WHERE status='completed'),
               COUNT(*) FILTER (WHERE email_found IS TRUE),
               COUNT(*) FILTER (WHERE status IN ('queued','processing'))
        FROM {BACKFILL_TABLE}
        GROUP BY tier ORDER BY tier
        """
    ).fetchall()
    remaining = conn.execute(
        """
        SELECT COUNT(*), COUNT(*) FILTER (WHERE icp_fit IS TRUE)
        FROM discovery_leads
        WHERE status IN ('icp_qualified','email_failed','email_enriching')
          AND COALESCE(creator_email,'')=''
          AND COALESCE(email_enrichment_excluded,false)=false
        """
    ).fetchone()
    return {
        "by_tier_status": [
            {"tier": int(row[0]), "status": row[1], "count": int(row[2]), "emails_found": int(row[3])}
            for row in rows
        ],
        "channel_attempts": int(run[0]),
        "channels_processed": int(unique[0]),
        "emails_found": int(unique[1]),
        "backfill_remaining": int(unique[2]),
        "tier_summary": [
            {
                "tier": int(row[0]),
                "seeded": int(row[1]),
                "processed": int(row[2]),
                "emails_found": int(row[3]),
                "remaining": int(row[4]),
            }
            for row in tiers
        ],
        "actual_cost_usd": round(float(run[2]), 6),
        "budget_cost_usd": round(float(run[3]), 6),
        "runs": int(run[4]),
        "remaining_active_queue": int(remaining[0]),
        "remaining_active_queue_icp": int(remaining[1]),
    }


def next_batch(conn, batch_size: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT b.lead_id, b.tier, b.attempts, d.youtube_channel_id, d.channel_url
        FROM {BACKFILL_TABLE} b
        JOIN discovery_leads d ON d.id=b.lead_id
        WHERE b.status='queued' AND COALESCE(d.creator_email,'')=''
        ORDER BY b.tier ASC,
                 CASE WHEN b.icp_fit IS TRUE THEN 0 ELSE 1 END,
                 b.last_discovered_at DESC NULLS LAST,
                 b.lead_id DESC
        LIMIT ?
        """,
        [batch_size],
    ).fetchall()
    if not rows:
        return []
    ids = [row[0] for row in rows]
    placeholders = ",".join("?" for _ in ids)
    conn.execute(
        f"""
        UPDATE {BACKFILL_TABLE}
        SET status='processing', attempts=attempts+1, updated_at=CURRENT_TIMESTAMP
        WHERE lead_id IN ({placeholders})
        """,
        ids,
    )
    return [
        {
            "id": row[0],
            "tier": int(row[1]),
            "attempt": int(row[2] or 0) + 1,
            "youtube_channel_id": str(row[3] or ""),
            "channel_url": str(row[4] or ""),
        }
        for row in rows
    ]


def process_batch(conn, batch: list[dict[str, Any]]) -> dict[str, Any]:
    urls = [_channel_url(row["youtube_channel_id"], row["channel_url"]) for row in batch]
    response = apify_trakk_enrich(urls, timeout_seconds=ENRICHMENT_TIMEOUT_SECONDS, prefer_sync=False)
    errors = response.get("errors") or []
    fallback_error = "; ".join(
        str(item.get("message") or item.get("error") or "")
        for item in errors if isinstance(item, dict)
    )
    actor_failed = bool(errors) and not any(
        result.get("email") for result in response.get("results") or [] if isinstance(result, dict)
    )
    by_key = {
        _result_key(result): result
        for result in response.get("results") or []
        if isinstance(result, dict) and _result_key(result)
    }
    actual_cost = float(response.get("usage_total_usd") or 0)
    budget_cost = actual_cost
    if actor_failed:
        budget_cost = max(budget_cost, len(batch) * CONSERVATIVE_FAILED_RUN_COST_PER_CHANNEL)
    emails_found = 0
    hunter_ids = []
    greetings = []
    for lead in batch:
        url = _channel_url(lead["youtube_channel_id"], lead["channel_url"]).rstrip("/")
        result = by_key.get(lead["youtube_channel_id"]) or by_key.get(url) or {}
        if result.get("email"):
            _mark_enriched(conn, lead["id"], result)
            conn.execute(
                f"""
                UPDATE {BACKFILL_TABLE}
                SET status='completed', email_found=true, last_error=NULL,
                    completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
                WHERE lead_id=?
                """,
                [lead["id"]],
            )
            emails_found += 1
            greetings.append((lead["id"], result))
            continue
        failure = _short_error(result.get("error") or fallback_error or "no_email_found")
        if actor_failed and lead["attempt"] < 2:
            conn.execute(
                f"""
                UPDATE {BACKFILL_TABLE}
                SET status='queued', last_error=?, updated_at=CURRENT_TIMESTAMP
                WHERE lead_id=?
                """,
                [failure, lead["id"]],
            )
            conn.execute(
                "UPDATE discovery_leads SET email_enrichment_error=? WHERE id=?",
                [failure, lead["id"]],
            )
            continue
        conn.execute(
            """
            UPDATE discovery_leads
            SET status='email_failed', email_enrichment_error=?, email_enrichment_job_id=NULL
            WHERE id=?
            """,
            [failure, lead["id"]],
        )
        conn.execute(
            f"""
            UPDATE {BACKFILL_TABLE}
            SET status='completed', email_found=false, last_error=?,
                completed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
            WHERE lead_id=?
            """,
            [failure, lead["id"]],
        )
        hunter_ids.append(lead["id"])
    conn.execute(
        f"""
        INSERT INTO {RUN_TABLE}
            (apify_run_id, tier, channels, emails_found, actual_cost_usd,
             budget_cost_usd, status, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            str(response.get("run_id") or ""),
            min(row["tier"] for row in batch),
            len(batch),
            emails_found,
            actual_cost,
            budget_cost,
            "failed" if actor_failed else "completed",
            fallback_error[:500],
        ],
    )
    conn.commit()
    for lead_id, result in greetings:
        try:
            store_outreach_first_name_if_needed(lead_id, result)
        except Exception:
            pass
    for lead_id in hunter_ids:
        hunter = run_hunter_for_lead(lead_id)
        hunter_status = str(hunter.get("status") or "")
        update_conn = get_db()
        try:
            update_conn.execute(
                f"UPDATE {BACKFILL_TABLE} SET hunter_status=?, updated_at=CURRENT_TIMESTAMP WHERE lead_id=?",
                [hunter_status, lead_id],
            )
            update_conn.commit()
        finally:
            update_conn.close()
        if hunter_status == "limit_reached":
            break
    return {
        "channels": len(batch),
        "emails_found": emails_found,
        "actual_cost_usd": actual_cost,
        "budget_cost_usd": budget_cost,
        "actor_failed": actor_failed,
    }


def run(batch_size: int) -> None:
    conn = get_db()
    try:
        counts = seed_current_queue(conn)
        conn.commit()
        print(json.dumps({"seeded": counts, "progress": status(conn)}, sort_keys=True), flush=True)
        while True:
            progress = status(conn)
            if float(progress["budget_cost_usd"]) >= MAX_SPEND_USD:
                print(json.dumps({"stopped": "spend_cap", "progress": progress}, sort_keys=True), flush=True)
                return
            batch = next_batch(conn, batch_size)
            if not batch:
                print(json.dumps({"completed": True, "progress": status(conn)}, sort_keys=True), flush=True)
                return
            projected = len(batch) * CONSERVATIVE_FAILED_RUN_COST_PER_CHANNEL
            if float(progress["budget_cost_usd"]) + projected > MAX_SPEND_USD:
                allowed = int((MAX_SPEND_USD - float(progress["budget_cost_usd"])) / CONSERVATIVE_FAILED_RUN_COST_PER_CHANNEL)
                if allowed <= 0:
                    print(json.dumps({"stopped": "spend_cap", "progress": progress}, sort_keys=True), flush=True)
                    return
                conn.execute(
                    f"""
                    UPDATE {BACKFILL_TABLE}
                    SET status='queued', attempts=GREATEST(attempts-1, 0), updated_at=CURRENT_TIMESTAMP
                    WHERE lead_id IN ({','.join('?' for _ in batch[allowed:])})
                    """,
                    [row["id"] for row in batch[allowed:]],
                )
                batch = batch[:allowed]
            conn.commit()
            result = process_batch(conn, batch)
            print(json.dumps({"batch": result, "progress": status(conn)}, sort_keys=True), flush=True)
            if float(status(conn)["actual_cost_usd"]) > MAX_SPEND_USD:
                print(json.dumps({"stopped": "actual_spend_exceeded", "progress": status(conn)}, sort_keys=True), flush=True)
                return
            time.sleep(3)
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--batch-size", type=int, default=38)
    args = parser.parse_args()
    app = create_app()
    with app.app_context():
        if args.status:
            conn = get_db()
            try:
                print(json.dumps(status(conn), indent=2, sort_keys=True))
            finally:
                conn.close()
        else:
            run(max(1, min(50, args.batch_size)))


if __name__ == "__main__":
    main()
