from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.video_shorts.services.db import get_db, get_db_readonly


def _visible_member_count(conn: Any, niche_id: Any) -> int:
    row = conn.execute(
        """SELECT COUNT(DISTINCT youtube_channel_id) FROM niche_channels
           WHERE niche_id=? AND snapshot_date=(SELECT MAX(snapshot_date) FROM niche_channels WHERE niche_id=?)
             AND COALESCE(admin_exclude,FALSE)=FALSE
             AND COALESCE(approval_status,'approved')='approved'""",
        [niche_id, niche_id],
    ).fetchone()
    return int((row or [0])[0] or 0)


def finalize_growth_schedule(
    niche_id: Any, growth_report: dict[str, Any] | None, audit_report: dict[str, Any] | None,
) -> dict[str, Any]:
    conn = get_db()
    try:
        niche = conn.execute(
            """SELECT target_size,COALESCE(growth_low_yield_streak,0)
               FROM niches WHERE id=? AND COALESCE(growth_enabled,FALSE)=TRUE""",
            [niche_id],
        ).fetchone()
        if not niche:
            return {"status": "disabled"}
        target, previous_streak = int(niche[0] or 100), int(niche[1] or 0)
        visible = _visible_member_count(conn, niche_id)
        audited_added = int((audit_report or {}).get("pass") or 0)
        units = int((growth_report or {}).get("youtube_units") or 0)
        streak = previous_streak + 1 if audited_added < 3 else 0
        inefficient = units > 0 and (audited_added * 1000 / units) < 1
        complete = visible >= target or streak >= 2 or inefficient
        next_build = datetime.now(timezone.utc) + (timedelta(days=30) if complete else timedelta(days=1))
        conn.execute(
            """UPDATE niches SET growth_status=?,growth_natural_size=?,growth_next_build_at=?,
                      growth_low_yield_streak=? WHERE id=?""",
            ["complete" if complete else "growing", visible if complete else None,
             next_build, streak, niche_id],
        )
        conn.commit()
        return {
            "status": "complete" if complete else "growing", "visible_members": visible,
            "natural_size": visible if complete else None, "next_build_at": next_build,
            "audited_added": audited_added, "youtube_units": units, "low_yield_streak": streak,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def enqueue_due_growth_builds(now: datetime | None = None) -> dict[str, int]:
    """Queue at most one due build per niche; completed niches naturally recheck monthly."""
    now = now or datetime.now(timezone.utc)
    conn = get_db()
    try:
        rows = conn.execute(
            """SELECT id,growth_status FROM niches WHERE owner_type='brand' AND COALESCE(growth_enabled,FALSE)=TRUE
                 AND growth_next_build_at IS NOT NULL AND growth_next_build_at<=?
                 AND NOT EXISTS (
                     SELECT 1 FROM niche_channels nc WHERE nc.niche_id=niches.id
                       AND nc.approval_status='pending' AND nc.audit_status IN ('passed','unsure')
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
        return {"due": 0, "queued": 0}
    from app.video_shorts.services.brand_owned_niches import enqueue_niche_build

    queued = 0
    for row in rows:
        result = enqueue_niche_build(row[0], mark_change=True)
        queued += int(result.get("kind") in {"queued", "existing"})
    return {"due": len(rows), "queued": queued}
