from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.video_shorts.services.db import get_db, get_db_readonly


def _growth_member_count(conn: Any, niche_id: Any) -> int:
    """Count approved members plus audited channels awaiting admin approval."""
    row = conn.execute(
        """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
           WHERE niche_id=? AND snapshot_date=(SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?)
             AND COALESCE(admin_exclude,FALSE)=FALSE
             AND (
                 COALESCE(approval_status,'approved')='approved'
                 OR (approval_status='pending' AND audit_status IN ('passed','unsure'))
             )""",
        [niche_id, niche_id],
    ).fetchone()
    return int((row or [0])[0] or 0)


def finalize_growth_schedule(
    niche_id: Any, growth_report: dict[str, Any] | None, audit_report: dict[str, Any] | None,
) -> dict[str, Any]:
    if growth_report and growth_report.get("run_status") not in (None, "completed"):
        return {
            "status": "ignored_failed_run",
            "run_status": str(growth_report.get("run_status") or "unknown"),
        }
    conn = get_db()
    try:
        niche = conn.execute(
            """SELECT target_size,COALESCE(growth_low_yield_streak,0),
                      COALESCE(growth_low_yield_threshold,5)
               FROM niches WHERE id=? AND COALESCE(growth_enabled,FALSE)=TRUE""",
            [niche_id],
        ).fetchone()
        if not niche:
            return {"status": "disabled"}
        target, previous_streak = int(niche[0] or 100), int(niche[1] or 0)
        low_yield_threshold = max(1, int(niche[2] or 5))
        member_count = _growth_member_count(conn, niche_id)
        starting_members = int((growth_report or {}).get("starting_members") or member_count)
        # Stop-rule yield is the net growth in approved + awaiting-approval members.
        # This excludes old channels re-audited in legacy builds from inflating PASS counts.
        audited_added = max(0, member_count - starting_members)
        units = int((growth_report or {}).get("youtube_units") or 0)
        streak = previous_streak + 1 if audited_added < low_yield_threshold else 0
        inefficient = units > 0 and (audited_added * 1000 / units) < 1
        complete = member_count >= target or streak >= 2 or inefficient
        next_build = datetime.now(timezone.utc) + (timedelta(days=30) if complete else timedelta(days=1))
        conn.execute(
            """UPDATE niches SET growth_status=?,growth_natural_size=?,growth_next_build_at=?,
                      growth_low_yield_streak=? WHERE id=?""",
            ["complete" if complete else "growing", member_count if complete else None,
             next_build, streak, niche_id],
        )
        conn.commit()
        return {
            "status": "complete" if complete else "growing", "member_count": member_count,
            "visible_members": member_count, "natural_size": member_count if complete else None,
            "next_build_at": next_build, "audited_added": audited_added,
            "youtube_units": units, "low_yield_streak": streak,
            "low_yield_threshold": low_yield_threshold,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def enqueue_due_growth_builds(now: datetime | None = None) -> dict[str, int]:
    """Queue at most one due build per niche; completed niches naturally recheck monthly."""
    now = now or datetime.now(timezone.utc)
    from app.video_shorts.services.niche_candidate_discovery import (
        niche_daily_youtube_cap,
        niche_daily_youtube_used,
    )

    conn = get_db()
    try:
        # A growth-enabled niche created before scheduling was introduced may have no
        # date at all. Give it a future daily slot instead of immediately launching a
        # surprise build when a deploy or scheduler restart occurs.
        first_build_at = now + timedelta(days=1)
        initialized = conn.execute(
            """UPDATE niches SET growth_next_build_at=?
                 WHERE owner_type='brand' AND COALESCE(growth_enabled,FALSE)=TRUE
                   AND COALESCE(growth_status,'growing')<>'complete'
                   AND growth_next_build_at IS NULL""",
            [first_build_at],
        ).rowcount
        daily_cap = niche_daily_youtube_cap()
        daily_used = niche_daily_youtube_used()
        if daily_cap <= 0 or daily_used >= daily_cap:
            conn.commit()
            return {
                "due": 0, "queued": 0, "initialized": max(0, int(initialized or 0)),
                "quota_used": daily_used, "quota_cap": daily_cap,
            }
        rows = conn.execute(
            """SELECT id,growth_status FROM niches
               WHERE owner_type='brand' AND COALESCE(growth_enabled,FALSE)=TRUE
                 AND growth_next_build_at IS NOT NULL AND growth_next_build_at<=?
                 AND (
                     COALESCE(growth_status,'growing')='complete'
                     OR (
                         COALESCE(growth_status,'growing')<>'complete'
                         AND (SELECT COUNT(DISTINCT nc.youtube_channel_id)
                                FROM niche_channels nc
                               WHERE nc.niche_id=niches.id
                                 AND nc.snapshot_date=(SELECT MAX(nc2.snapshot_date)
                                                        FROM niche_channels nc2
                                                       WHERE nc2.niche_id=niches.id)
                                 AND COALESCE(nc.admin_exclude,FALSE)=FALSE
                                 AND (
                                     COALESCE(nc.approval_status,'approved')='approved'
                                     OR (nc.approval_status='pending'
                                         AND nc.audit_status IN ('passed','unsure'))
                                 )
                             ) < COALESCE(niches.target_size,100)
                     )
                 )
               ORDER BY growth_next_build_at LIMIT 10""",
            [now],
        ).fetchall()
        for niche_id, status in rows:
            claimed_until = now + (timedelta(days=30) if str(status) == "complete" else timedelta(days=1))
            conn.execute("UPDATE niches SET growth_next_build_at=? WHERE id=?", [claimed_until, niche_id])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if not rows:
        return {
            "due": 0, "queued": 0, "initialized": max(0, int(initialized or 0)),
            "quota_used": daily_used, "quota_cap": daily_cap,
        }
    from app.video_shorts.services.brand_owned_niches import enqueue_niche_build

    queued = 0
    for row in rows:
        result = enqueue_niche_build(row[0], mark_change=True)
        queued += int(result.get("kind") in {"queued", "existing"})
    return {
        "due": len(rows), "queued": queued, "initialized": max(0, int(initialized or 0)),
        "quota_used": daily_used, "quota_cap": daily_cap,
    }
