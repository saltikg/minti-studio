from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from app.video_shorts.services import tenant_media
from app.video_shorts.services.db import get_db
from app.video_shorts.services.storage import get_media_storage


logger = logging.getLogger(__name__)
TABLE = "shorts_youtube_thumbnail_jobs"
MAX_WAIT = timedelta(hours=2)


def _utc_now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def _clean_error(exc: Exception) -> str:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None:
        return f"YouTube API HTTP {status}"
    message = str(exc or exc.__class__.__name__).replace("\n", " ")
    message = re.sub(r"https?://\S+", "[url]", message)
    message = re.sub(
        r"(?i)(token|authorization|bearer|session)[=: ]+\S+", r"\1=[redacted]", message,
    )
    message = " ".join(message.split())
    return message[:500]


def _generated_video_id(conn, *, user_id: str, brand_id: str, filename: str) -> Optional[int]:
    row = conn.execute(
        """
        SELECT id
          FROM shorts_generated_videos
         WHERE CAST(user_id AS VARCHAR)=?
           AND CAST(brand_id AS VARCHAR)=?
           AND clip_filename=?
         ORDER BY updated_at DESC, id DESC
         LIMIT 1
        """,
        [str(user_id), str(brand_id), Path(str(filename or "")).name],
    ).fetchone()
    return int(row[0]) if row else None


def enqueue_after_upload(
    *,
    schedule_id: str,
    user_id: str,
    brand_id: str,
    youtube_video_id: str,
    filename: str,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Persist one idempotent post-upload thumbnail job for a generated Short."""
    conn = get_db()
    try:
        generated_video_id = _generated_video_id(
            conn, user_id=user_id, brand_id=brand_id, filename=filename,
        )
        if generated_video_id is None:
            return None
        current = now or _utc_now()
        job_id = str(uuid4())
        row = conn.execute(
            f"""
            INSERT INTO {TABLE} (
                id, generated_video_id, schedule_id, user_id, brand_id,
                youtube_video_id, status, attempts, next_attempt_at,
                deadline_at, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
            ON CONFLICT (generated_video_id) DO NOTHING
            RETURNING id
            """,
            [
                job_id, generated_video_id, str(schedule_id), str(user_id),
                str(brand_id), str(youtube_video_id), current,
                current + MAX_WAIT, current, current,
            ],
        ).fetchone()
        conn.commit()
        if row:
            return str(row[0])
        existing = conn.execute(
            f"SELECT id FROM {TABLE} WHERE generated_video_id=?",
            [generated_video_id],
        ).fetchone()
        return str(existing[0]) if existing else None
    finally:
        conn.close()


def _parse_plan_entry(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def select_thumbnail_image(
    conn, *, generated_video_id: int, user_id: str, brand_id: str,
) -> Optional[Dict[str, str]]:
    """Choose the active tenant-owned cover, falling back to the rendered poster."""
    cover = conn.execute(
        """
        SELECT storage_key
          FROM shorts_clip_covers
         WHERE generated_video_id=?
           AND CAST(owner_user_id AS VARCHAR)=?
           AND CAST(brand_id AS VARCHAR)=?
           AND status='ready'
           AND storage_key IS NOT NULL
         LIMIT 1
        """,
        [generated_video_id, str(user_id), str(brand_id)],
    ).fetchone()
    if cover and str(cover[0] or "").strip():
        return {"source": "cover", "storage_key": str(cover[0]).strip()}

    generated = conn.execute(
        """
        SELECT raw_plan_entry_json
          FROM shorts_generated_videos
         WHERE id=?
           AND CAST(user_id AS VARCHAR)=?
           AND CAST(brand_id AS VARCHAR)=?
         LIMIT 1
        """,
        [generated_video_id, str(user_id), str(brand_id)],
    ).fetchone()
    entry = _parse_plan_entry(generated[0]) if generated else {}
    poster_filename = Path(str(entry.get("poster_filename") or "")).name
    if not poster_filename:
        return None
    poster_key = tenant_media.poster_key(poster_filename)
    asset = conn.execute(
        """
        SELECT file_path
          FROM shorts_storage_assets
         WHERE file_key=?
           AND CAST(user_id AS VARCHAR)=?
           AND CAST(brand_id AS VARCHAR)=?
           AND file_type='short_poster'
           AND status='active'
         LIMIT 1
        """,
        [poster_key, str(user_id), str(brand_id)],
    ).fetchone()
    if not asset:
        return None
    location = tenant_media.storage_location(asset[0])
    return {"source": "poster", "storage_key": location["storage_key"]}


def _retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(300, 30 * (2 ** min(max(0, attempts - 1), 4))))


def _update_pending(job_id: str, *, attempts: int, error: Optional[str] = None) -> None:
    conn = get_db()
    try:
        row = conn.execute(
            f"SELECT deadline_at FROM {TABLE} WHERE id=? AND status='pending'",
            [job_id],
        ).fetchone()
        now = _utc_now()
        if not row:
            return
        if row[0] and now >= row[0]:
            conn.execute(
                f"UPDATE {TABLE} SET status='failed',last_error=?,updated_at=? WHERE id=? AND status='pending'",
                [error or "YouTube processing did not finish within two hours.", now, job_id],
            )
        else:
            conn.execute(
                f"UPDATE {TABLE} SET next_attempt_at=?,last_error=?,updated_at=? WHERE id=? AND status='pending'",
                [now + _retry_delay(attempts), error, now, job_id],
            )
        conn.commit()
    finally:
        conn.close()


def process_due_job(*, now: Optional[datetime] = None) -> bool:
    """Run one short poll/set attempt. Called by the dedicated scheduler tick."""
    current = now or _utc_now()
    conn = get_db()
    try:
        row = conn.execute(
            f"""
            SELECT id,generated_video_id,user_id,brand_id,youtube_video_id,
                   attempts,deadline_at
              FROM {TABLE}
             WHERE status='pending' AND next_attempt_at<=?
             ORDER BY next_attempt_at,created_at
             LIMIT 1
            """,
            [current],
        ).fetchone()
        if not row:
            return False
        job_id = str(row[0])
        attempts = int(row[5] or 0) + 1
        if row[6] and current >= row[6]:
            conn.execute(
                f"UPDATE {TABLE} SET status='failed',last_error=?,updated_at=? WHERE id=? AND status='pending'",
                ["YouTube processing did not finish within two hours.", current, job_id],
            )
            conn.commit()
            return True
        claimed = conn.execute(
            f"""
            UPDATE {TABLE}
               SET attempts=?,next_attempt_at=?,updated_at=?
             WHERE id=? AND status='pending' AND next_attempt_at<=?
            RETURNING id
            """,
            [attempts, current + timedelta(minutes=2), current, job_id, current],
        ).fetchone()
        conn.commit()
        if not claimed:
            return False
        generated_video_id = int(row[1])
        user_id, brand_id, youtube_video_id = str(row[2]), str(row[3]), str(row[4])
    finally:
        conn.close()

    from app.video_shorts.services.youtube_oauth import (
        get_video_processing_status,
        set_youtube_thumbnail,
    )

    try:
        processing_status = get_video_processing_status(
            youtube_video_id, user_id=user_id, brand_id=brand_id,
        )
        if processing_status != "succeeded" and processing_status not in {"failed", "terminated"}:
            _update_pending(job_id, attempts=attempts)
            return True
        if processing_status != "succeeded":
            conn = get_db()
            try:
                conn.execute(
                    f"UPDATE {TABLE} SET status='failed',last_error=?,updated_at=? WHERE id=? AND status='pending'",
                    [f"YouTube processing ended with status: {processing_status or 'unknown'}.", _utc_now(), job_id],
                )
                conn.commit()
            finally:
                conn.close()
            return True

        conn = get_db()
        try:
            image = select_thumbnail_image(
                conn, generated_video_id=generated_video_id,
                user_id=user_id, brand_id=brand_id,
            )
        finally:
            conn.close()
        if not image:
            raise FileNotFoundError("No active cover or rendered poster is available.")

        temporary = get_media_storage().download_to_temp(image["storage_key"])
        try:
            set_youtube_thumbnail(
                youtube_video_id, image_path=str(temporary),
                user_id=user_id, brand_id=brand_id,
            )
        finally:
            cleanup = getattr(temporary, "cleanup", None)
            if callable(cleanup):
                cleanup()

        conn = get_db()
        try:
            finished = _utc_now()
            conn.execute(
                f"""
                UPDATE {TABLE}
                   SET status='set',last_error=NULL,image_source=?,image_key=?,
                       set_at=?,updated_at=?
                 WHERE id=? AND status='pending'
                """,
                [image["source"], image["storage_key"], finished, finished, job_id],
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.warning("YouTube thumbnail attempt deferred job_id=%s error=%s", job_id, _clean_error(exc))
        _update_pending(job_id, attempts=attempts, error=_clean_error(exc))
        return True
