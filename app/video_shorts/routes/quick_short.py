import shutil
import subprocess
import tempfile
import uuid
import math
import os
from hashlib import sha256
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.services import tenant_media
from app.video_shorts.config import VIDEOS_DIR
from app.video_shorts.routes.auth import _client_ip
from app.video_shorts.services.auth_protection import RateLimitRule, check_rate_limits
from app.video_shorts.services.brands import current_brand_id, ensure_brand_schema
from app.video_shorts.services.db import (
    _ensure_video_crop_schema,
    get_db,
    get_db_readonly,
    ensure_channel_owner_schema,
    ensure_storage_user_schema,
)
from app.video_shorts.services.media_utils import (
    _format_time_label,
    normalize_source_video_for_streaming,
)
from app.video_shorts.services.media_duration import probe_exact_media_duration_seconds
from app.video_shorts.services.disk_guard import (
    USER_FACING_DISK_GUARD_MESSAGE,
    disk_guard_triggered,
)
from app.video_shorts.services.quick_short_flow import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_INGESTING,
    STATUS_INPUT,
    STATUS_PUBLISHING,
    STATUS_RENDERING,
    STATUS_REVIEW,
    create_session,
    ensure_quick_short_schema,
    get_latest_session,
    get_session,
    update_session,
)
from app.video_shorts.services.render_jobs import (
    JOB_TYPE_INGEST_YOUTUBE,
    JOB_TYPE_NORMALIZE_UPLOAD,
    JOB_TYPE_PUBLISH_SHORT,
    JOB_TYPE_TRANSCRIBE_UPLOAD,
    enqueue_job,
    enqueue_preview_frame_job,
    enqueue_worker_job,
    get_job,
    update_job_payload,
)
from app.video_shorts.services.storage import (
    build_storage_reference,
    get_media_storage,
    is_storage_reference,
    put_file_for_owner,
    public_url_for_stored_media,
)
from app.video_shorts.services.user_events import track_event
from app.video_shorts.services.usage_metering import check_source_video_quota
from app.video_shorts.services.free_tool_analytics import request_device_type, track_free_tool_event
from app.video_shorts.services.free_tool_pending import store_pending_free_tool_video
from app.video_shorts.services.youtube_oauth import has_refresh_token
from app.video_shorts.routes import generation
from app.video_shorts.youtube_api import (
    YoutubeApiError,
    YoutubeInputError,
    extract_video_id,
    fetch_video_metadata,
    parse_youtube_video_input,
)
from src.trends.instagram_tokens import InstagramTokenStoreError, get_instagram_credentials

MAX_QUICK_SHORT_SECONDS = 120 * 60
ALLOWED_UPLOAD_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
LOCAL_CHANNEL_NAME = "Local uploads"
MUSIC_CHANNEL_NAME = "Music channel"
PODCAST_CHANNEL_NAME = "Podcast channel"
MULTIPART_UPLOAD_PART_SIZE_BYTES = 10 * 1024 * 1024
MULTIPART_UPLOAD_MIN_PART_SIZE_BYTES = 5 * 1024 * 1024
MULTIPART_UPLOAD_URL_TTL_SECONDS = 6 * 60 * 60
MULTIPART_UPLOAD_MAX_PARTS = 10_000
MAX_UPLOAD_BYTES_PER_FILE = 3 * 1024 * 1024 * 1024
FREE_TOOL_METADATA_RATE_LIMITS = [RateLimitRule(limit=30, window_seconds=3600)]


class SourceVideoQuotaError(ValueError):
    def __init__(self, message: str, *, code: str, status_code: int = 403):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def free_tool_duration_bucket(duration_seconds: Any) -> str:
    try:
        seconds = float(duration_seconds or 0)
    except (TypeError, ValueError):
        seconds = 0
    if seconds < 30 * 60:
        return "<30"
    if seconds < 60 * 60:
        return "30-60"
    return "60+"


def _normalize_timestamp(value):
    if not value:
        return None
    return value


def _get_or_create_channel(conn, meta, owner_id, brand_id):
    channel_key = meta.get("channel_id")
    if not channel_key:
        return None
    row = conn.execute(
        """
        SELECT channel_id, owner_user_id, brand_id
        FROM youtube_channels
        WHERE youtube_channel_id = ?
        ORDER BY channel_id ASC
        LIMIT 1
        """,
        [channel_key],
    ).fetchone()
    if row:
        existing_owner_id = str(row[1] or "").strip() or None
        existing_brand_id = str(row[2] or "").strip() or None
        requested_owner_id = str(owner_id or "").strip() or None
        requested_brand_id = str(brand_id or "").strip() or None
        if (
            requested_owner_id
            and requested_brand_id
            and (existing_owner_id != requested_owner_id or existing_brand_id != requested_brand_id)
        ):
            current_app.logger.warning(
                "Refusing to overwrite youtube_channels ownership for %s: existing owner=%s brand=%s requested owner=%s brand=%s",
                channel_key,
                existing_owner_id,
                existing_brand_id,
                requested_owner_id,
                requested_brand_id,
            )
        return row[0]

    channel_name = meta.get("channel_title") or "YouTube Channel"
    channel_url = f"https://www.youtube.com/channel/{channel_key}"
    notes = "Quick Short import"
    next_channel_id = _next_channel_id(conn)
    conn.execute(
        """
        INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, youtube_channel_id, is_active, brand_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [next_channel_id, channel_name, channel_url, notes, owner_id, channel_key, True, brand_id],
    )
    row = conn.execute(
        "SELECT channel_id FROM youtube_channels WHERE youtube_channel_id = ? LIMIT 1",
        [channel_key],
    ).fetchone()
    return row[0] if row else None


def _get_or_create_local_channel(conn, owner_id, brand_id):
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, LOCAL_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, LOCAL_CHANNEL_NAME, brand_id],
        ).fetchone()
    if row:
        return row[0]
    next_channel_id = _next_channel_id(conn)
    conn.execute(
        """
        INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, is_active, brand_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [next_channel_id, LOCAL_CHANNEL_NAME, "local://uploads", "Local uploads", owner_id, True, brand_id],
    )
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, LOCAL_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, LOCAL_CHANNEL_NAME, brand_id],
        ).fetchone()
    return row[0] if row else None


def _get_or_create_music_channel(conn, owner_id, brand_id):
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, MUSIC_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, MUSIC_CHANNEL_NAME, brand_id],
        ).fetchone()
    if row:
        return row[0]
    next_channel_id = _next_channel_id(conn)
    conn.execute(
        """
        INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, is_active, brand_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [next_channel_id, MUSIC_CHANNEL_NAME, "local://music-uploads", "Music-only local uploads", owner_id, True, brand_id],
    )
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, MUSIC_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, MUSIC_CHANNEL_NAME, brand_id],
        ).fetchone()
    return row[0] if row else None


def _get_or_create_podcast_channel(conn, owner_id, brand_id):
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, PODCAST_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, PODCAST_CHANNEL_NAME, brand_id],
        ).fetchone()
    if row:
        return row[0]
    next_channel_id = _next_channel_id(conn)
    conn.execute(
        """
        INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, is_active, brand_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [next_channel_id, PODCAST_CHANNEL_NAME, "local://podcast-uploads", "Podcast local uploads", owner_id, True, brand_id],
    )
    if brand_id is None:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id IS NULL
            """,
            [owner_id, PODCAST_CHANNEL_NAME],
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [owner_id, PODCAST_CHANNEL_NAME, brand_id],
        ).fetchone()
    return row[0] if row else None


def _probe_duration_seconds(target: Path | str, *, context: str = "") -> Optional[float]:
    try:
        return probe_exact_media_duration_seconds(
            target,
            context=context or f"target={Path(str(target)).name}",
        )
    except Exception:
        return None


def _get_user_storage_usage(conn, user_id: str) -> Dict[str, int]:
    row = conn.execute(
        """
        SELECT
            u.custom_limit_bytes,
            p.quota_bytes,
            COALESCE(SUM(a.size_bytes), 0) AS used_bytes
        FROM shorts_users u
        LEFT JOIN shorts_storage_plans p ON p.plan_id = u.plan_id
        LEFT JOIN shorts_storage_assets a
          ON a.user_id = u.id AND (a.status = 'active' OR a.status IS NULL)
        WHERE u.id = ?
        GROUP BY u.custom_limit_bytes, p.quota_bytes
        """,
        [user_id],
    ).fetchone()
    if not row:
        return {"used_bytes": 0, "limit_bytes": 0}
    limit_bytes = row[0] or row[1] or 0
    used_bytes = int(row[2] or 0)
    return {"used_bytes": used_bytes, "limit_bytes": limit_bytes}


def _get_user_upload_limits(conn, user_id: str) -> Dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            COALESCE(p.max_upload_duration_seconds, 0) AS max_upload_duration_seconds,
            COALESCE(p.max_upload_size_bytes, 0) AS max_upload_size_bytes,
            COALESCE(p.label, 'Current plan') AS plan_label
        FROM shorts_users u
        LEFT JOIN shorts_storage_plans p ON p.plan_id = u.plan_id
        WHERE u.id = ?
        LIMIT 1
        """,
        [user_id],
    ).fetchone()
    if not row:
        return {"max_upload_duration_seconds": 0, "max_upload_size_bytes": 0, "plan_label": "Current plan"}
    return {
        "max_upload_duration_seconds": int(row[0] or 0),
        "max_upload_size_bytes": int(row[1] or 0),
        "plan_label": str(row[2] or "Current plan"),
    }


def _format_duration_limit(seconds: int) -> str:
    total_seconds = max(0, int(seconds or 0))
    total_minutes = total_seconds // 60
    if total_minutes and total_minutes <= 60:
        return f"{total_minutes} minutes"
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    return f"{total_minutes} minutes"


def _format_duration_observed(seconds: int) -> str:
    total_seconds = max(0, int(seconds or 0))
    total_minutes = total_seconds // 60
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{total_minutes}m"


def _format_size_limit(bytes_count: int) -> str:
    size = max(0, int(bytes_count or 0))
    gb = size / float(1024 ** 3)
    if gb >= 1:
        rounded = round(gb, 1)
        label = int(rounded) if float(rounded).is_integer() else rounded
        return f"{label} GB"
    mb = round(size / float(1024 ** 2))
    return f"{int(mb)} MB"


def _declared_upload_size_bytes(upload_file) -> int:
    raw_length = request.content_length
    if raw_length is None:
        raw_length = getattr(upload_file, "content_length", None)
    try:
        return int(raw_length or 0)
    except (TypeError, ValueError):
        return 0


def _size_limit_message(*, size_bytes: int, plan_label: str, limit_bytes: int) -> str:
    return (
        f"This file is {_format_size_limit(size_bytes)}. "
        f"Your {plan_label} plan allows up to {_format_size_limit(limit_bytes)} per video."
    )


def _per_file_size_limit_message() -> str:
    return "This file is over the 3GB per-file limit. Please choose a smaller file."


def _duration_limit_message(*, duration_seconds: int, plan_label: str, limit_seconds: int) -> str:
    return (
        f"This video is {_format_duration_observed(duration_seconds)}. "
        f"Your {plan_label} plan allows up to {_format_duration_limit(limit_seconds)} per video."
    )


def _validate_upload_size(*, size_bytes: int, limits: Dict[str, Any]):
    if size_bytes < 0:
        return "Choose a file first."
    if size_bytes == 0:
        return None
    if size_bytes <= 0:
        return "Choose a file first."
    plan_limit_bytes = int(limits.get("max_upload_size_bytes") or 0)
    effective_limit_bytes = MAX_UPLOAD_BYTES_PER_FILE
    if plan_limit_bytes > 0:
        effective_limit_bytes = min(effective_limit_bytes, plan_limit_bytes)
    if effective_limit_bytes and size_bytes > effective_limit_bytes:
        if effective_limit_bytes == MAX_UPLOAD_BYTES_PER_FILE:
            return _per_file_size_limit_message()
        return _size_limit_message(
            size_bytes=size_bytes,
            plan_label=str(limits.get("plan_label") or "Current"),
            limit_bytes=effective_limit_bytes,
        )
    return None


def _validate_upload_duration(*, duration_seconds: Optional[int], limits: Dict[str, Any]):
    limit_seconds = int(limits.get("max_upload_duration_seconds") or 0)
    if not limit_seconds or not duration_seconds:
        return None
    if int(duration_seconds) > limit_seconds:
        return _duration_limit_message(
            duration_seconds=int(duration_seconds),
            plan_label=str(limits.get("plan_label") or "Current"),
            limit_seconds=limit_seconds,
        )
    return None


def source_video_quota_error(user_id: str, duration_seconds: Any) -> Optional[SourceVideoQuotaError]:
    quota = check_source_video_quota(user_id, duration_seconds)
    if quota.get("allowed", False):
        return None
    if quota.get("reason") == "video_duration":
        message = _duration_limit_message(
            duration_seconds=int(float(duration_seconds or 0)),
            plan_label=str(quota.get("plan_label") or "Current"),
            limit_seconds=int(quota.get("max_duration_seconds") or 0),
        )
        return SourceVideoQuotaError(message, code="source_video_too_long", status_code=413)
    needed_minutes = float(quota.get("requested_minutes") or 0)
    remaining_minutes = float(quota.get("remaining_minutes") or 0)
    message = (
        f"This video is {generation._format_transcription_minutes_label(needed_minutes)}, "
        f"but you have {generation._format_transcription_minutes_label(remaining_minutes)} "
        "of transcription left this month."
    )
    return SourceVideoQuotaError(message, code="transcription_limit_reached", status_code=403)


def _ensure_postgres_youtube_videos_id_default(conn) -> None:
    if getattr(conn, "backend_name", "") != "postgres":
        return
    try:
        row = conn.execute(
            """
            SELECT column_default
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'youtube_videos'
              AND column_name = 'id'
            """
        ).fetchone()
        default_expr = str(row[0] or "") if row else ""
        if "nextval(" in default_expr:
            return
        conn.execute("CREATE SEQUENCE IF NOT EXISTS youtube_videos_id_seq")
        max_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM youtube_videos").fetchone()
        max_id = int(max_row[0] or 0) if max_row else 0
        if max_id > 0:
            conn.execute("SELECT setval('youtube_videos_id_seq', ?, true)", [max_id])
        else:
            conn.execute("SELECT setval('youtube_videos_id_seq', 1, false)")
        conn.execute("ALTER TABLE youtube_videos ALTER COLUMN id SET DEFAULT nextval('youtube_videos_id_seq')")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _next_channel_id(conn) -> int:
    row = conn.execute("SELECT COALESCE(MAX(channel_id), 0) + 1 FROM youtube_channels").fetchone()
    try:
        return int(row[0]) if row else 1
    except Exception:
        return 1


def _upsert_storage_asset(file_key: str, file_path: str, size_bytes: int, user_id: Optional[str]) -> None:
    if not file_key or not file_path:
        return
    conn = get_db()
    try:
        tenant_media.upsert_asset(conn, file_key=file_key, file_path=file_path,
                                 file_type="downloaded", size_bytes=size_bytes,
                                 user_id=user_id)
        conn.commit()
    finally:
        conn.close()


def _create_uploaded_video_record(
    *,
    conn,
    current_user,
    brand_id,
    upload_kind: str,
    video_id: str,
    filename: str,
    source_key: str,
    duration_seconds,
    media_duration_seconds=None,
):
    ensure_brand_schema(conn)
    ensure_channel_owner_schema(conn)
    _ensure_video_crop_schema(conn)
    source_reference = build_storage_reference(source_key)
    if upload_kind == "music":
        channel_id = _get_or_create_music_channel(conn, current_user.get("id"), brand_id)
    elif upload_kind == "podcast":
        channel_id = _get_or_create_podcast_channel(conn, current_user.get("id"), brand_id)
    else:
        channel_id = _get_or_create_local_channel(conn, current_user.get("id"), brand_id)
    if not channel_id:
        raise ValueError("Local channel could not be created.")
    title = Path(filename).stem or "Uploaded media"
    try:
        conn.execute(
            """
            INSERT INTO youtube_videos
                (channel_id, video_id, title, published_at, thumbnail_url, fetch_transcript,
                 duration_seconds, media_duration_seconds, view_count, like_count, comment_count, video_url, owner_user_id,
                 brand_id, download_status, downloaded_at, is_music_only, transcript_status, subtitle_style)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', now(), ?, 'pending', ?)
            """,
            [
                channel_id,
                video_id,
                title,
                datetime.utcnow().isoformat(),
                None,
                False,
                int(float(duration_seconds)) if duration_seconds is not None else None,
                media_duration_seconds,
                None,
                None,
                None,
                source_reference,
                current_user.get("id"),
                brand_id,
                bool(upload_kind == "music"),
                "karaoke",
            ],
        )
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.execute(
            """
            INSERT INTO youtube_videos
                (channel_id, video_id, title, published_at, thumbnail_url, fetch_transcript,
                 duration_seconds, media_duration_seconds, view_count, like_count, comment_count, video_url, owner_user_id,
                 brand_id, download_status, downloaded_at, transcript_status, subtitle_style)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', now(), 'pending', ?)
            """,
            [
                channel_id,
                video_id,
                title,
                datetime.utcnow().isoformat(),
                None,
                False,
                int(float(duration_seconds)) if duration_seconds is not None else None,
                media_duration_seconds,
                None,
                None,
                None,
                source_reference,
                current_user.get("id"),
                brand_id,
                "karaoke",
            ],
        )
    row = conn.execute(
        "SELECT id FROM youtube_videos WHERE video_id = ? AND owner_user_id = ? AND brand_id = ?",
        [video_id, current_user.get("id"), brand_id],
    ).fetchone()
    conn.commit()
    if row:
        generation.apply_autopilot_design_to_video(
            owner_user_id=str(current_user.get("id") or ""),
            brand_id=str(brand_id or ""),
            video_pk=int(row[0]),
            force=True,
        )
    track_event(
        current_user["id"],
        "video_uploaded",
        video_id=video_id,
    )
    return row[0] if row else None


def _enqueue_uploaded_video_jobs(
    *,
    session_id: str,
    current_user,
    brand_id,
    video_id: str,
    video_pk: int,
    source_key: str,
    size_bytes: int,
    duration_seconds,
):
    _upsert_storage_asset(
        f"downloaded:{Path(source_key).name}",
        f"s3://{source_key}",
        int(size_bytes or 0),
        current_user.get("id"),
    )
    normalize_input_hash = sha256(
        f"quick-upload-normalize:{current_user['id']}:{brand_id}:{video_id}:{source_key}".encode("utf-8")
    ).hexdigest()
    normalize_result = enqueue_worker_job(
        user_id=current_user["id"],
        job_type=JOB_TYPE_NORMALIZE_UPLOAD,
        payload={
            "quick_session_id": session_id,
            "video_pk": int(video_pk),
            "video_id": video_id,
            "source_key": source_key,
            "owner_user_id": current_user["id"],
            "brand_id": brand_id,
            "duration_seconds": duration_seconds,
            "ingest_source": "user_local_upload",
        },
        input_hash=normalize_input_hash,
        priority=100,
    )
    if normalize_result.get("kind") == "cached":
        enqueue_preview_frame_job(
            owner_user_id=current_user["id"],
            brand_id=brand_id,
            video_pk=int(video_pk),
            source_key=source_key,
            duration_seconds=duration_seconds,
        )
    job_input_hash = sha256(f"quick-upload:{current_user['id']}:{brand_id}:{video_id}".encode("utf-8")).hexdigest()
    enqueue_result = enqueue_job(
        user_id=current_user["id"],
        job_type=JOB_TYPE_TRANSCRIBE_UPLOAD,
        payload={
            "quick_session_id": session_id,
            "video_pk": int(video_pk),
            "video_id": video_id,
            "source_key": source_key,
            "owner_user_id": current_user["id"],
            "brand_id": brand_id,
            "duration_seconds": duration_seconds,
            "ingest_source": "user_local_upload",
        },
        input_hash=job_input_hash,
    )
    job = enqueue_result.get("job") or {}
    return update_session(
        session_id,
        status=STATUS_INGESTING,
        video_pk=int(video_pk),
        video_id=video_id,
        ingest_job_id=job.get("id"),
        result={
            "stage": "preparing",
            "message": "Preparing your video...",
            "normalize": {"status": "queued", "message": "Preparing your video on the server..."},
            "transcript": {"status": "queued", "message": "Preparing your transcript..."},
        },
    ), job


def _finalize_uploaded_s3_object(
    *,
    current_user,
    brand_id,
    session,
    source_key: str,
):
    upload_payload = (session.get("payload") or {}).get("upload") or {}
    video_id = str(upload_payload.get("video_id") or "").strip()
    filename = str(upload_payload.get("filename") or "").strip()
    if not video_id or not filename or not source_key:
        return None, None, _json_error("Upload payload is incomplete.")
    if disk_guard_triggered(operation="quick_short_upload_complete", log=current_app.logger):
        return None, None, _json_error(USER_FACING_DISK_GUARD_MESSAGE, 503, code="system_busy")
    storage = get_media_storage()
    try:
        probe_target = storage.public_url(source_key) if getattr(storage, "backend_name", "local") == "s3" else source_key
        probed_duration_seconds = _probe_duration_seconds(
            probe_target,
            context=f"source_key={source_key}",
        )
    except Exception:
        current_app.logger.exception("Failed to probe uploaded media duration source_key=%s", source_key)
        probed_duration_seconds = None
    conn_ro = get_db_readonly()
    try:
        limits = _get_user_upload_limits(conn_ro, current_user["id"])
    finally:
        conn_ro.close()
    duration_error = _validate_upload_duration(duration_seconds=probed_duration_seconds, limits=limits)
    if duration_error:
        try:
            storage.delete(source_key)
        except Exception:
            current_app.logger.exception("Failed to delete rejected upload source_key=%s", source_key)
        return None, None, _json_error(duration_error, 413, code="upload_too_long")
    duration_seconds = probed_duration_seconds if probed_duration_seconds is not None else upload_payload.get("duration_seconds")
    conn = get_db()
    try:
        video_pk = _create_uploaded_video_record(
            conn=conn,
            current_user=current_user,
            brand_id=brand_id,
            upload_kind=str(session.get("upload_kind") or "video").strip().lower(),
            video_id=video_id,
            filename=filename,
            source_key=source_key,
            duration_seconds=duration_seconds,
            media_duration_seconds=probed_duration_seconds,
        )
    finally:
        conn.close()
    if not video_pk:
        return None, None, _json_error("Video record could not be created.")
    finalized_session, job = _enqueue_uploaded_video_jobs(
        session_id=session["id"],
        current_user=current_user,
        brand_id=brand_id,
        video_id=video_id,
        video_pk=int(video_pk),
        source_key=source_key,
        size_bytes=int(upload_payload.get("size_bytes") or 0),
        duration_seconds=duration_seconds,
    )
    return finalized_session, job, None


def _multipart_part_size(total_size: int) -> int:
    size = max(MULTIPART_UPLOAD_PART_SIZE_BYTES, MULTIPART_UPLOAD_MIN_PART_SIZE_BYTES)
    if total_size > 0:
        min_required = math.ceil(total_size / MULTIPART_UPLOAD_MAX_PARTS)
        if min_required > size:
            size = min_required
    size = max(size, MULTIPART_UPLOAD_MIN_PART_SIZE_BYTES)
    return size


def _multipart_part_count(total_size: int, part_size: int) -> int:
    if total_size <= 0:
        return 0
    return int(math.ceil(total_size / float(part_size)))


def _multipart_upload_urls(storage, *, key: str, upload_id: str, part_count: int) -> List[Dict[str, Any]]:
    urls: List[Dict[str, Any]] = []
    for part_number in range(1, part_count + 1):
        presigned_url = storage.client.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": storage.bucket_name,
                "Key": key,
                "UploadId": upload_id,
                "PartNumber": part_number,
            },
            ExpiresIn=MULTIPART_UPLOAD_URL_TTL_SECONDS,
            HttpMethod="PUT",
        )
        urls.append(
            {
                "part_number": part_number,
                "presigned_url": presigned_url,
            }
        )
    return urls


def _upsert_video(conn, meta, channel_id, owner_id, brand_id):
    video_id = meta.get("video_id")
    if not video_id:
        return None
    existing = conn.execute(
        "SELECT id, download_status FROM youtube_videos WHERE video_id = ? AND owner_user_id = ? AND brand_id = ?",
        [video_id, owner_id, brand_id],
    ).fetchone()
    if existing:
        video_pk, download_status = existing
        if (download_status or "").lower() != "downloaded":
            conn.execute(
                """
                UPDATE youtube_videos
                SET download_status = 'pending',
                    channel_id = COALESCE(channel_id, ?),
                    owner_user_id = COALESCE(owner_user_id, ?),
                    brand_id = COALESCE(brand_id, ?)
                WHERE id = ?
                """,
                [channel_id, owner_id, brand_id, video_pk],
            )
        return video_pk, False

    conn.execute(
        """
        INSERT INTO youtube_videos
            (channel_id, video_id, title, published_at, thumbnail_url, fetch_transcript,
             duration_seconds, view_count, like_count, comment_count, video_url, owner_user_id, brand_id, download_status, subtitle_style)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            channel_id,
            video_id,
            meta.get("title"),
            _normalize_timestamp(meta.get("published_at")),
            meta.get("thumbnail_url"),
            False,
            meta.get("duration_seconds"),
            meta.get("view_count"),
            meta.get("like_count"),
            meta.get("comment_count"),
            f"https://www.youtube.com/watch?v={video_id}",
            owner_id,
            brand_id,
            "pending",
            "karaoke",
        ],
    )
    row = conn.execute(
        "SELECT id FROM youtube_videos WHERE video_id = ? AND owner_user_id = ? AND brand_id = ?",
        [video_id, owner_id, brand_id],
    ).fetchone()
    return (row[0], True) if row else (None, False)


def _require_quick_user():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return None, redirect(url_for("video_shorts_bp.login", next=request.url))
    return current_user, None


def _free_tool_metadata_preview_visible() -> bool:
    enabled = str(os.getenv("FREE_TOOL_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    return bool(enabled or session.get("free_tool_preview"))


def _free_tool_metadata_rate_limit_allowed() -> tuple[bool, int]:
    allowed, _retry_after = check_rate_limits(
        "free-tool-youtube-metadata",
        [_client_ip()],
        FREE_TOOL_METADATA_RATE_LIMITS,
    )
    return bool(allowed), int(_retry_after or 0)


def _ensure_quick_schema() -> None:
    schema_conn = get_db()
    ensure_brand_schema(schema_conn)
    ensure_channel_owner_schema(schema_conn)
    ensure_storage_user_schema(schema_conn)
    ensure_quick_short_schema(schema_conn)
    _ensure_postgres_youtube_videos_id_default(schema_conn)
    schema_conn.close()


def _source_video_public_url(video_id: str, stored_source: str = "") -> str:
    if not video_id:
        return ""
    if is_storage_reference(stored_source):
        resolved = public_url_for_stored_media(stored_source)
        if resolved:
            return resolved
    storage = get_media_storage()
    local_storage = get_media_storage("local")
    streamable_key = f"videos/{video_id}_streamable.mp4"
    streamable_local = VIDEOS_DIR / f"{video_id}_streamable.mp4"
    if streamable_local.exists():
        return local_storage.public_url(streamable_key)
    if getattr(storage, "backend_name", "local") == "s3":
        try:
            if storage.exists(streamable_key):
                return storage.public_url(streamable_key)
        except Exception:
            pass
    for suffix in (".mp4", ".mov", ".mkv", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"):
        key = f"videos/{video_id}{suffix}"
        local_candidate = VIDEOS_DIR / f"{video_id}{suffix}"
        if local_candidate.exists():
            return local_storage.public_url(key)
        if getattr(storage, "backend_name", "local") == "s3":
            try:
                if storage.exists(key):
                    return storage.public_url(key)
            except Exception:
                continue
    return ""


def _suggest_clip_from_segments(segments: list[dict], fallback_duration: Any) -> Dict[str, Any]:
    if segments:
        first = segments[0] or {}
        start = float(first.get("start") or 0.0)
        end = float(first.get("end") or 0.0)
        if end <= start:
            end = start + 20.0
        end = min(end, start + 30.0)
        title = str((first.get("tr_text") or first.get("text") or "First short").strip())[:80] or "First short"
        excerpt = str((first.get("tr_text") or first.get("text") or "").strip())
        return {
            "clip_start_seconds": round(start, 3),
            "clip_end_seconds": round(end, 3),
            "clip_title": title,
            "excerpt": excerpt,
        }
    duration = float(fallback_duration or 30.0)
    return {
        "clip_start_seconds": 0.0,
        "clip_end_seconds": round(min(duration, 30.0), 3),
        "clip_title": "First short",
        "excerpt": "",
    }


def _build_session_payload(session: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not session:
        return None
    payload = dict(session)
    payload["video"] = None
    payload["transcript"] = {"full_text": "", "segments": []}
    payload["job"] = None
    payload["render_job"] = None
    payload["publish_job"] = None
    payload["connections"] = {"youtube": False, "instagram": False}
    video_pk = session.get("video_pk")
    video_id = session.get("video_id")
    if video_pk or video_id:
        conn = get_db_readonly()
        try:
            row = conn.execute(
                """
                SELECT id, video_id, title, thumbnail_url, duration_seconds, download_status, transcript_status, video_url
                FROM youtube_videos
                WHERE id = ?
                """,
                [video_pk],
            ).fetchone() if video_pk else None
            if row:
                payload["video"] = {
                    "id": row[0],
                    "video_id": row[1],
                    "title": row[2],
                    "thumbnail_url": row[3],
                    "duration_seconds": row[4],
                    "duration_label": _format_duration_observed(int(float(row[4]))) if row[4] is not None else None,
                    "download_status": row[5],
                    "transcript_status": row[6],
                    "source_url": _source_video_public_url(row[1], row[7] or ""),
                }
            if video_id:
                transcript_text, segments = generation._fetch_transcript(conn, video_id, video_pk=video_pk)
                payload["transcript"] = {
                    "full_text": transcript_text or "",
                    "segments": [
                        {
                            "start": seg.get("start"),
                            "end": seg.get("end"),
                            "start_label": _format_time_label(seg.get("start")),
                            "end_label": _format_time_label(seg.get("end")) if seg.get("end") is not None else None,
                            "text": (seg.get("tr_text") or seg.get("text") or seg.get("ar_text") or "").strip(),
                        }
                        for seg in (segments or [])
                    ],
                }
                if not payload.get("clip_start_seconds") and payload["transcript"]["segments"]:
                    payload.update(_suggest_clip_from_segments(segments, payload["video"]["duration_seconds"] if payload["video"] else None))
        except Exception:
            current_app.logger.exception("Failed to build quick short session payload for session=%s", session.get("id"))
        finally:
            conn.close()
    ingest_job_id = str(session.get("ingest_job_id") or "").strip()
    if ingest_job_id:
        payload["job"] = get_job(ingest_job_id, user_id=session.get("user_id"))
    render_job_id = str(session.get("render_job_id") or "").strip()
    if render_job_id:
        payload["render_job"] = get_job(render_job_id, user_id=session.get("user_id"))
    publish_job_id = str(session.get("publish_job_id") or "").strip()
    if publish_job_id:
        payload["publish_job"] = get_job(publish_job_id, user_id=session.get("user_id"))
    try:
        brand_id = session.get("brand_id")
        user_id = str(session.get("user_id") or "").strip()
        payload["connections"]["youtube"] = bool(user_id and has_refresh_token(user_id, brand_id=brand_id))
        if user_id:
            try:
                payload["connections"]["instagram"] = bool(get_instagram_credentials(user_id))
            except InstagramTokenStoreError:
                payload["connections"]["instagram"] = False
    except Exception:
        current_app.logger.exception("Failed to resolve quick short connections for session=%s", session.get("id"))
    if payload.get("video_id") and (payload.get("status") == STATUS_DONE or (payload.get("render_job") or {}).get("status") == "done"):
        try:
            plan_entries = generation._load_plan_entries(payload["video_id"]) or []
            if plan_entries:
                entry = plan_entries[0]
                clip_filename = str(entry.get("output_filename") or entry.get("clip_filename") or "").strip()
                if clip_filename:
                    payload["result"] = {
                        **(payload.get("result") or {}),
                        "clip_filename": clip_filename,
                        "clip_url": generation._short_public_url(clip_filename),
                        "publish_status": entry.get("publish_status"),
                        "title": entry.get("title"),
                        "yt_video_id": entry.get("yt_video_id"),
                    }
        except Exception:
            current_app.logger.exception("Failed to resolve quick short output for session=%s", session.get("id"))
    return payload


def _json_error(message: str, status: int = 400, **extra: Any):
    payload = {"ok": False, "message": message}
    payload.update(extra)
    return jsonify(payload), status


def build_quick_short_session_status_payload(current_user: Dict[str, Any], session_id: str) -> tuple[Dict[str, Any], int]:
    _ensure_quick_schema()
    clean_session_id = str(session_id or "").strip()
    quick_session = get_session(clean_session_id, user_id=current_user["id"]) if clean_session_id else None
    return {"ok": True, "session": _build_session_payload(quick_session)}, 200


def create_youtube_ingest_session_for_user(
    *,
    user_id: str,
    brand_id: Optional[str],
    video_url: str,
    meta: Dict[str, Any],
    source: str = "quick",
    existing_video_pk: Optional[int] = None,
    existing_video_id: Optional[str] = None,
    job_payload_extra: Optional[Dict[str, Any]] = None,
    watcher_decided_by: str = "system",
    watcher_decision_reason: str = "already imported",
) -> Dict[str, Any]:
    video_id = str(meta.get("video_id") or "").strip() or extract_video_id(video_url) or ""
    if not video_id:
        raise ValueError("Enter a valid YouTube video URL.")
    meta = dict(meta or {})
    meta["video_id"] = video_id
    if not bool((job_payload_extra or {}).get("quota_exempt")):
        quota_error = source_video_quota_error(user_id, meta.get("duration_seconds"))
        if quota_error:
            raise quota_error
    _ensure_quick_schema()
    conn = get_db()
    try:
        ensure_brand_schema(conn)
        if existing_video_pk:
            existing_row = conn.execute(
                """
                SELECT video_id
                FROM youtube_videos
                WHERE id = ?
                  AND CAST(owner_user_id AS VARCHAR) = CAST(? AS VARCHAR)
                  AND brand_id IS NOT DISTINCT FROM ?
                  AND deleted_at IS NULL
                LIMIT 1
                """,
                [int(existing_video_pk), str(user_id), brand_id],
            ).fetchone()
            if not existing_row:
                raise ValueError("Video not found.")
            video_pk = int(existing_video_pk)
            existing_video_id = str(existing_row[0] or existing_video_id or "").strip()
        else:
            video_pk, video_created = _upsert_video(conn, meta, None, user_id, brand_id)
            if brand_id:
                from app.video_shorts.services.autopilot_channel_decisions import (
                    mark_imported_watcher_video_processed,
                )

                mark_imported_watcher_video_processed(
                    conn,
                    owner_user_id=str(user_id),
                    brand_id=str(brand_id),
                    youtube_video_id=video_id,
                    decided_by=watcher_decided_by,
                    reason=watcher_decision_reason,
                )
        if existing_video_pk:
            video_created = False
        conn.commit()
        track_event(user_id, "video_uploaded", video_id=video_id)
    finally:
        conn.close()
    if not video_pk:
        raise RuntimeError("Video record could not be created.")
    if video_created:
        generation.apply_autopilot_design_to_video(
            owner_user_id=str(user_id),
            brand_id=str(brand_id or ""),
            video_pk=int(video_pk),
            force=True,
        )
    if existing_video_id:
        video_id = str(existing_video_id).strip()
    payload = {"meta": meta}
    if source:
        payload["source"] = source
    quick_session = create_session(
        user_id=user_id,
        brand_id=brand_id,
        source_type="youtube",
        source_url=video_url,
        payload=payload,
    )
    job_input_hash = sha256(f"quick-youtube:{user_id}:{brand_id}:{video_id}".encode("utf-8")).hexdigest()
    job_payload = {
        "quick_session_id": quick_session["id"],
        "video_pk": int(video_pk),
        "video_id": video_id,
        "video_url": video_url,
        "duration_seconds": meta.get("duration_seconds"),
        "brand_id": brand_id,
        "ingest_source": "user_youtube_import",
    }
    job_payload.update(job_payload_extra or {})
    enqueue_result = enqueue_job(
        user_id=user_id,
        job_type=JOB_TYPE_INGEST_YOUTUBE,
        payload=job_payload,
        input_hash=job_input_hash,
        max_attempts=6,
    )
    job = enqueue_result.get("job") or {}
    quick_session = update_session(
        quick_session["id"],
        status=STATUS_INGESTING,
        video_pk=int(video_pk),
        video_id=video_id,
        ingest_job_id=job.get("id"),
        result={"stage": "queued", "message": "Queued for ingest."},
    )
    return {
        "video_pk": int(video_pk),
        "video_id": video_id,
        "session": quick_session,
        "quick_session_id": str(quick_session["id"]),
        "job": job,
        "job_id": job.get("id"),
        "cached": enqueue_result.get("kind") == "cached",
    }


def ingest_youtube_for_user(
    *,
    user_id: str,
    brand_id: Optional[str],
    video_url: str,
    source: str = "quick",
    existing_video_pk: Optional[int] = None,
    existing_video_id: Optional[str] = None,
    job_payload_extra: Optional[Dict[str, Any]] = None,
    watcher_decided_by: str = "system",
    watcher_decision_reason: str = "already imported",
) -> Dict[str, Any]:
    parsed_input = parse_youtube_video_input(video_url)
    video_id = parsed_input.video_id
    if not video_id:
        raise YoutubeInputError(video_url, parsed_input.rejection_reason or "unreadable_link")
    meta = fetch_video_metadata(video_id)
    duration = meta.get("duration_seconds")
    if duration is not None and duration > MAX_QUICK_SHORT_SECONDS:
        raise ValueError("The YouTube video must be 120 minutes or shorter.")
    return create_youtube_ingest_session_for_user(
        user_id=user_id,
        brand_id=brand_id,
        video_url=f"https://www.youtube.com/watch?v={video_id}",
        meta=meta,
        source=source,
        existing_video_pk=existing_video_pk,
        existing_video_id=existing_video_id,
        job_payload_extra=job_payload_extra,
        watcher_decided_by=watcher_decided_by,
        watcher_decision_reason=watcher_decision_reason,
    )


@video_shorts_bp.route("/shorts/quick", methods=["GET"])
def quick_short():
    return redirect(url_for("video_shorts_bp.my_videos_page"))


@video_shorts_bp.route("/shorts/quick/api/session", methods=["GET"])
def quick_short_session_api():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    session_id = (request.args.get("session_id") or "").strip()
    payload, status = build_quick_short_session_status_payload(current_user, session_id)
    return jsonify(payload), status


@video_shorts_bp.route("/shorts/quick/api/youtube-metadata", methods=["POST"])
def quick_short_youtube_metadata():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        if not _free_tool_metadata_preview_visible():
            return jsonify({"error": "unauthorized"}), 401
        allowed, retry_after = _free_tool_metadata_rate_limit_allowed()
        if not allowed:
            response = jsonify({"ok": False, "error": "Too many preview requests. Please try again later."})
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
    data = request.get_json(silent=True) if request.is_json else request.form
    video_url = str((data.get("video_url") if data else "") or "").strip()
    is_free_tool_lookup = str((data.get("source") if data else "") or "").strip().lower() == "free_tool"
    parsed_input = parse_youtube_video_input(video_url)
    video_id = parsed_input.video_id
    if not video_id:
        return _json_error(
            parsed_input.message or "We couldn't read that YouTube link.",
            code="url_rejected",
            rejection_reason=parsed_input.rejection_reason,
        )
    try:
        meta = fetch_video_metadata(video_id)
    except YoutubeApiError as exc:
        return _json_error(str(exc))
    except Exception:
        current_app.logger.exception("YouTube metadata preview failed video_id=%s", video_id)
        return _json_error("We couldn't read that YouTube video right now.")
    duration = meta.get("duration_seconds")
    logged_in = bool(current_user and not current_user.get("is_guest"))
    duration_bucket = free_tool_duration_bucket(duration)
    if is_free_tool_lookup:
        canonical_url = f"https://www.youtube.com/watch?v={video_id}"
        locale = "tr" if str(session.get("free_tool_lang") or "").strip().lower() == "tr" else "en"
        store_pending_free_tool_video(canonical_url, locale=locale)
        analytics_metadata = {
            "duration_bucket": duration_bucket,
            "logged_in": logged_in,
            "device": request_device_type(),
        }
        track_free_tool_event(
            "free_tool_lookup",
            current_user=current_user,
            video_id=video_id,
            status=duration_bucket,
            metadata=analytics_metadata,
        )
        if not logged_in and duration is not None and float(duration) > 30 * 60:
            track_free_tool_event(
                "free_tool_length_gate_shown",
                current_user=current_user,
                video_id=video_id,
                status=duration_bucket,
                metadata=analytics_metadata,
            )
    quota_error = source_video_quota_error(str(current_user["id"]), duration) if logged_in else None
    return jsonify(
        {
            "ok": True,
            "logged_in": logged_in,
            "quota": {
                "allowed": quota_error is None,
                "message": str(quota_error or ""),
                "code": quota_error.code if quota_error else "",
                "upgrade_url": url_for("video_shorts_bp.shorts_storage_plans") if quota_error else "",
            },
            "video": {
                "video_id": video_id,
                "title": meta.get("title") or f"https://www.youtube.com/watch?v={video_id}",
                "thumbnail_url": meta.get("thumbnail_url") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                "duration_seconds": duration,
                "duration_label": _format_duration_observed(int(duration or 0)) if duration else "",
                "channel_title": meta.get("channel_title") or "",
            },
        }
    )


@video_shorts_bp.route("/shorts/quick/api/ingest-youtube", methods=["POST"])
def quick_short_ingest_youtube():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    data = request.get_json(silent=True) if request.is_json else request.form
    video_url = str((data.get("video_url") if data else "") or "").strip()
    try:
        result = ingest_youtube_for_user(
            user_id=current_user["id"],
            brand_id=brand_id,
            video_url=video_url,
        )
    except YoutubeInputError as exc:
        track_event(
            current_user["id"],
            "client_error",
            status="url_rejected",
            metadata={
                "error_type": "url_rejected",
                "path": request.path,
                "method": request.method,
                "sanitized_input": exc.sanitized_input,
                "rejection_reason": exc.reason,
            },
        )
        return _json_error(
            str(exc),
            code="url_rejected",
            rejection_reason=exc.reason,
        )
    except SourceVideoQuotaError as exc:
        return _json_error(
            str(exc),
            exc.status_code,
            code=exc.code,
            upgrade_url=url_for("video_shorts_bp.shorts_storage_plans"),
        )
    except ValueError as exc:
        return _json_error(str(exc))
    except YoutubeApiError as exc:
        return _json_error(str(exc))
    except Exception:
        return _json_error("We couldn't read that YouTube video right now.")
    return jsonify({
        "ok": True,
        "session": _build_session_payload(result["session"]),
        "job_id": result.get("job_id"),
        "cached": result.get("cached"),
    })


@video_shorts_bp.route("/shorts/quick/api/upload/presign", methods=["POST"])
def quick_short_upload_presign():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    data = request.get_json(silent=True) or {}
    filename = Path((data.get("filename") or "").strip()).name
    upload_kind = str(data.get("upload_kind") or "video").strip().lower()
    size_bytes = int(data.get("size_bytes") or 0)
    content_type = (data.get("content_type") or "").strip() or "application/octet-stream"
    if upload_kind not in {"video", "music", "podcast"}:
        upload_kind = "video"
    if not filename:
        return _json_error("Choose a file first.")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        return _json_error("Unsupported file format.")
    conn_ro = get_db_readonly()
    try:
        limits = _get_user_upload_limits(conn_ro, current_user["id"])
        usage = _get_user_storage_usage(conn_ro, current_user["id"])
    finally:
        conn_ro.close()
    size_error = _validate_upload_size(size_bytes=size_bytes, limits=limits)
    if size_error:
        return _json_error(size_error, 413, code="upload_too_large")
    if disk_guard_triggered(operation="quick_short_upload_presign", log=current_app.logger):
        return _json_error(USER_FACING_DISK_GUARD_MESSAGE, 503, code="system_busy")
    limit_bytes = usage.get("limit_bytes") or 0
    if limit_bytes and usage["used_bytes"] + size_bytes > limit_bytes:
        return _json_error("Storage limit is full. Free up space or upgrade first.", 403, code="storage_full")
    video_id = f"local_{uuid.uuid4().hex}"
    source_key = f"videos/{video_id}{ext}"
    storage = get_media_storage()
    if getattr(storage, "backend_name", "local") != "s3" or not getattr(storage, "client", None):
        return _json_error("Direct upload is only available when S3 storage is enabled.", 500)
    presigned_url = storage.client.generate_presigned_url(
        "put_object",
        Params={"Bucket": storage.bucket_name, "Key": source_key},
        ExpiresIn=3600,
        HttpMethod="PUT",
    )
    session = create_session(
        user_id=current_user["id"],
        brand_id=brand_id,
        source_type="upload",
        upload_kind=upload_kind,
        source_filename=filename,
        payload={
            "upload": {
                "video_id": video_id,
                "source_key": source_key,
                "filename": filename,
                "size_bytes": size_bytes,
                "content_type": content_type,
            }
        },
    )
    return jsonify(
        {
            "ok": True,
            "session_id": session["id"],
            "video_id": video_id,
            "upload_url": presigned_url,
            "source_key": source_key,
            "headers": {},
        }
    )


@video_shorts_bp.route("/shorts/quick/api/upload/multipart/start", methods=["POST"])
def quick_short_upload_multipart_start():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    data = request.get_json(silent=True) or {}
    filename = Path((data.get("filename") or "").strip()).name
    upload_kind = str(data.get("upload_kind") or "video").strip().lower()
    total_size = int(data.get("total_size") or data.get("size_bytes") or 0)
    content_type = (data.get("content_type") or "").strip() or "application/octet-stream"
    if upload_kind not in {"video", "music", "podcast"}:
        upload_kind = "video"
    if not filename:
        return _json_error("Choose a file first.")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        return _json_error("Unsupported file format.")
    conn_ro = get_db_readonly()
    try:
        limits = _get_user_upload_limits(conn_ro, current_user["id"])
        usage = _get_user_storage_usage(conn_ro, current_user["id"])
    finally:
        conn_ro.close()
    size_error = _validate_upload_size(size_bytes=total_size, limits=limits)
    if size_error:
        return _json_error(size_error, 413, code="upload_too_large")
    if disk_guard_triggered(operation="quick_short_upload_multipart_start", log=current_app.logger):
        return _json_error(USER_FACING_DISK_GUARD_MESSAGE, 503, code="system_busy")
    limit_bytes = usage.get("limit_bytes") or 0
    if limit_bytes and usage["used_bytes"] + total_size > limit_bytes:
        return _json_error("Storage limit is full. Free up space or upgrade first.", 403, code="storage_full")
    video_id = f"local_{uuid.uuid4().hex}"
    source_key = f"videos/{video_id}{ext}"
    storage = get_media_storage()
    if getattr(storage, "backend_name", "local") != "s3" or not getattr(storage, "client", None):
        return _json_error("Direct upload is only available when S3 storage is enabled.", 500)
    part_size = _multipart_part_size(total_size)
    part_count = _multipart_part_count(total_size, part_size)
    if part_count <= 0:
        return _json_error("Choose a file first.")
    if part_count > MULTIPART_UPLOAD_MAX_PARTS:
        return _json_error("This upload requires too many parts. Try a smaller file.", 413, code="too_many_parts")
    try:
        multipart = storage.client.create_multipart_upload(
            Bucket=storage.bucket_name,
            Key=source_key,
            ContentType=content_type,
        )
        upload_id = str(multipart.get("UploadId") or "").strip()
    except Exception:
        current_app.logger.exception("Failed to start multipart upload source_key=%s", source_key)
        return _json_error("Couldn't start multipart upload right now.", 502, code="multipart_start_failed")
    if not upload_id:
        return _json_error("Couldn't start multipart upload.")
    upload_urls = _multipart_upload_urls(
        storage,
        key=source_key,
        upload_id=upload_id,
        part_count=part_count,
    )
    session = create_session(
        user_id=current_user["id"],
        brand_id=brand_id,
        source_type="upload",
        upload_kind=upload_kind,
        source_filename=filename,
        payload={
            "upload": {
                "video_id": video_id,
                "source_key": source_key,
                "filename": filename,
                "size_bytes": total_size,
                "content_type": content_type,
                "multipart": {
                    "upload_id": upload_id,
                    "part_size": part_size,
                    "part_count": part_count,
                    "expected_size_bytes": total_size,
                },
            }
        },
    )
    return jsonify(
        {
            "ok": True,
            "session_id": session["id"],
            "video_id": video_id,
            "source_key": source_key,
            "upload_id": upload_id,
            "part_size": part_size,
            "part_count": part_count,
            "expires_in": MULTIPART_UPLOAD_URL_TTL_SECONDS,
            "parts": upload_urls,
        }
    )


@video_shorts_bp.route("/shorts/quick/api/upload/complete", methods=["POST"])
def quick_short_upload_complete():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    session = get_session(session_id, user_id=current_user["id"])
    if not session:
        return _json_error("Upload session not found.", 404)
    upload_payload = (session.get("payload") or {}).get("upload") or {}
    source_key = str(upload_payload.get("source_key") or "").strip()
    session, job, error_response = _finalize_uploaded_s3_object(
        current_user=current_user,
        brand_id=brand_id,
        session=session,
        source_key=source_key,
    )
    if error_response is not None:
        return error_response
    return jsonify({"ok": True, "session": _build_session_payload(session), "job_id": job.get("id")})


@video_shorts_bp.route("/shorts/quick/api/upload/multipart/complete", methods=["POST"])
def quick_short_upload_multipart_complete():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    source_key = str(data.get("key") or "").strip()
    completed_parts = data.get("parts") or []
    session = get_session(session_id, user_id=current_user["id"])
    if not session:
        return _json_error("Upload session not found.", 404)
    upload_payload = (session.get("payload") or {}).get("upload") or {}
    multipart_payload = upload_payload.get("multipart") or {}
    upload_id = str(multipart_payload.get("upload_id") or data.get("upload_id") or "").strip()
    expected_key = str(upload_payload.get("source_key") or "").strip()
    if not upload_id or not expected_key:
        return _json_error("Upload payload is incomplete.")
    if source_key and source_key != expected_key:
        return _json_error("Upload key does not match the session.", 403)
    if not isinstance(completed_parts, list) or not completed_parts:
        return _json_error("Complete upload requires the uploaded parts list.")
    try:
        sorted_parts = sorted(
            [
                {
                    "ETag": str(part.get("etag") or "").strip(),
                    "PartNumber": int(part.get("part_number")),
                }
                for part in completed_parts
                if str(part.get("etag") or "").strip() and part.get("part_number") is not None
            ],
            key=lambda part: int(part["PartNumber"]),
        )
    except Exception:
        return _json_error("Uploaded parts are invalid.")
    if not sorted_parts:
        return _json_error("Complete upload requires the uploaded parts list.")
    storage = get_media_storage()
    try:
        storage.client.complete_multipart_upload(
            Bucket=storage.bucket_name,
            Key=expected_key,
            UploadId=upload_id,
            MultipartUpload={"Parts": sorted_parts},
        )
    except Exception:
        current_app.logger.exception(
            "Failed to complete multipart upload session_id=%s source_key=%s",
            session_id,
            expected_key,
        )
        return _json_error("Couldn't complete multipart upload right now.", 502, code="multipart_complete_failed")
    session, job, error_response = _finalize_uploaded_s3_object(
        current_user=current_user,
        brand_id=brand_id,
        session=session,
        source_key=expected_key,
    )
    if error_response is not None:
        return error_response
    return jsonify({"ok": True, "session": _build_session_payload(session), "job_id": job.get("id")})


@video_shorts_bp.route("/shorts/quick/api/upload/multipart/abort", methods=["POST"])
def quick_short_upload_multipart_abort():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    source_key = str(data.get("key") or "").strip()
    session = get_session(session_id, user_id=current_user["id"])
    if not session:
        return _json_error("Upload session not found.", 404)
    upload_payload = (session.get("payload") or {}).get("upload") or {}
    multipart_payload = upload_payload.get("multipart") or {}
    upload_id = str(multipart_payload.get("upload_id") or data.get("upload_id") or "").strip()
    expected_key = str(upload_payload.get("source_key") or "").strip()
    if not upload_id or not expected_key:
        return _json_error("Upload payload is incomplete.")
    if source_key and source_key != expected_key:
        return _json_error("Upload key does not match the session.", 403)
    storage = get_media_storage()
    try:
        storage.client.abort_multipart_upload(
            Bucket=storage.bucket_name,
            Key=expected_key,
            UploadId=upload_id,
        )
    except Exception:
        current_app.logger.exception(
            "Failed to abort multipart upload session_id=%s source_key=%s",
            session_id,
            expected_key,
        )
        return _json_error("Couldn't cancel multipart upload right now.", 502, code="multipart_abort_failed")
    session = update_session(
        session["id"],
        status=STATUS_FAILED,
        result={"stage": "cancelled", "message": "Upload cancelled."},
    )
    return jsonify({"ok": True, "session": _build_session_payload(session)})


def _create_uploaded_video_session_and_enqueue(
    *,
    current_user,
    brand_id,
    filename: str,
    upload_kind: str,
    video_id: str,
    source_key: str,
    size_bytes: int,
    duration_seconds,
):
    session = create_session(
        user_id=current_user["id"],
        brand_id=brand_id,
        source_type="upload",
        upload_kind=upload_kind,
        source_filename=filename,
        payload={
            "upload": {
                "video_id": video_id,
                "source_key": source_key,
                "filename": filename,
                "size_bytes": size_bytes,
                "content_type": "",
            }
        },
    )
    conn = get_db()
    try:
        video_pk = _create_uploaded_video_record(
            conn=conn,
            current_user=current_user,
            brand_id=brand_id,
            upload_kind=upload_kind,
            video_id=video_id,
            filename=filename,
            source_key=source_key,
            duration_seconds=duration_seconds,
            media_duration_seconds=duration_seconds,
        )
    finally:
        conn.close()
    if not video_pk:
        raise ValueError("Video record could not be created.")
    session, job = _enqueue_uploaded_video_jobs(
        session_id=session["id"],
        current_user=current_user,
        brand_id=brand_id,
        video_id=video_id,
        video_pk=int(video_pk),
        source_key=source_key,
        size_bytes=int(size_bytes or 0),
        duration_seconds=duration_seconds,
    )
    return session, job


@video_shorts_bp.route("/shorts/quick/api/upload/direct", methods=["POST"])
def quick_short_upload_direct():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    brand_id = current_brand_id()
    upload_kind = str(request.form.get("upload_kind") or "video").strip().lower()
    if upload_kind not in {"video", "music", "podcast"}:
        upload_kind = "video"
    file = request.files.get("file")
    if not file:
        return _json_error("Choose a file first.")
    filename = Path(file.filename or "").name
    if not filename:
        return _json_error("Choose a file first.")
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        return _json_error("Unsupported file format.")
    conn_ro = get_db_readonly()
    try:
        limits = _get_user_upload_limits(conn_ro, current_user["id"])
        usage = _get_user_storage_usage(conn_ro, current_user["id"])
    finally:
        conn_ro.close()
    declared_size_bytes = _declared_upload_size_bytes(file)
    size_error = _validate_upload_size(size_bytes=declared_size_bytes, limits=limits)
    if size_error:
        return _json_error(size_error, 413, code="upload_too_large")
    if disk_guard_triggered(operation="quick_short_upload_direct", log=current_app.logger):
        return _json_error(USER_FACING_DISK_GUARD_MESSAGE, 503, code="system_busy")
    temp_dir = VIDEOS_DIR.parent / "tmp_uploads"
    temp_dir.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=ext, dir=str(temp_dir))
    temp_path = Path(handle.name)
    handle.close()
    try:
        file.save(temp_path)
        size_bytes = temp_path.stat().st_size if temp_path.exists() else 0
        size_error = _validate_upload_size(size_bytes=size_bytes, limits=limits)
        if size_error:
            return _json_error(size_error, 413, code="upload_too_large")
        duration_seconds = _probe_duration_seconds(temp_path)
        duration_error = _validate_upload_duration(duration_seconds=duration_seconds, limits=limits)
        if duration_error:
            return _json_error(duration_error, 413, code="upload_too_long")
        limit_bytes = usage.get("limit_bytes") or 0
        if limit_bytes and usage["used_bytes"] + size_bytes > limit_bytes:
            return _json_error("Storage limit is full. Free up space or upgrade first.", 403, code="storage_full")
        video_id = f"local_{uuid.uuid4().hex}"
        source_key = f"videos/{video_id}{ext}"
        upload_source_path = normalize_source_video_for_streaming(temp_path, log=current_app.logger)
        put_file_for_owner(upload_source_path, source_key, owner_user_id=current_user.get("id"))
        session, job = _create_uploaded_video_session_and_enqueue(
            current_user=current_user,
            brand_id=brand_id,
            filename=filename,
            upload_kind=upload_kind,
            video_id=video_id,
            source_key=source_key,
            size_bytes=size_bytes,
            duration_seconds=float(duration_seconds) if duration_seconds is not None else None,
        )
        return jsonify({"ok": True, "session": _build_session_payload(session), "job_id": job.get("id")})
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except Exception:
            pass


def _sync_quick_plan_entry(video_id: str, *, title: str, start: float, end: float, video_pk=None) -> int:
    entries = generation._load_plan_entries(video_id,video_pk=video_pk) or []
    if entries:
        entry = entries[0]
        entry["title"] = entry["yt_title"] = title
        entry["start"] = round(start, 3)
        entry["end"] = round(end, 3)
        entry["status"] = "pending"
        entry["excerpt"] = entry.get("excerpt") or ""
        entry["transcript_full"] = entry.get("transcript_full") or ""
        generation._write_plan_entries(video_id, entries,video_pk=video_pk)
        return int(entry.get("plan_index") or 1)
    conn_transcript = get_db_readonly()
    try:
        _, segments = generation._fetch_transcript(conn_transcript, video_id)
    finally:
        conn_transcript.close()
    transcript_full = generation.build_transcript_for_range(segments, start, end, prefer_tr=True) if segments else ""
    entries = [
        {
            "plan_index": 1,
            "title": title,
            "start": round(start, 3),
            "end": round(end, 3),
            "clip_filename": tenant_media.clip_filename(video_id, 1),
            "status": "pending",
            "transcript_full": transcript_full,
            "excerpt": transcript_full,
        }
    ]
    generation._write_plan_entries(video_id, entries,video_pk=video_pk)
    return 1


@video_shorts_bp.route("/shorts/quick/api/render", methods=["POST"])
def quick_short_render():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    session = get_session(session_id, user_id=current_user["id"])
    if not session or not session.get("video_pk") or not session.get("video_id"):
        return _json_error("Quick short session not found.", 404)
    guarded = generation._guard_youtube_clip_mutation(session["video_pk"], 1)
    if guarded is not None:
        return guarded
    start = float(data.get("clip_start_seconds") or session.get("clip_start_seconds") or 0.0)
    end = float(data.get("clip_end_seconds") or session.get("clip_end_seconds") or 0.0)
    title = str(data.get("clip_title") or session.get("clip_title") or "First short").strip()[:80] or "First short"
    plan_index = _sync_quick_plan_entry(session["video_id"], title=title, start=start, end=end, video_pk=session["video_pk"])
    app_obj = current_app._get_current_object()
    with app_obj.test_request_context(
        f"/video_shorts/generate/{int(session['video_pk'])}/autoclip",
        method="POST",
        data={"plan_index": str(plan_index), "title": title},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ):
        g.vs_current_user = current_user
        brand_id = current_brand_id()
        if brand_id:
            g.vs_current_brand = {"id": brand_id}
        response = generation.autoclip_video(int(session["video_pk"]))
    actual_response = response[0] if isinstance(response, tuple) else response
    status_code = response[1] if isinstance(response, tuple) and len(response) > 1 else getattr(actual_response, "status_code", 200)
    payload = actual_response.get_json(silent=True) or {}
    if status_code >= 400:
        return jsonify(payload), status_code
    job_id = payload.get("job_id")
    session = update_session(
        session["id"],
        status=STATUS_RENDERING,
        clip_start_seconds=start,
        clip_end_seconds=end,
        clip_title=title,
        render_job_id=job_id,
    )
    if job_id:
        job = get_job(job_id, user_id=current_user["id"]) or {}
        job_payload = job.get("payload") or {}
        if not job_payload.get("quick_session_id"):
            job_payload["quick_session_id"] = session["id"]
        update_job_payload(job_id, job_payload)
    return jsonify({"ok": True, "session": _build_session_payload(session), **payload}), status_code


@video_shorts_bp.route("/shorts/quick/api/publish", methods=["POST"])
def quick_short_publish():
    current_user, redirect_response = _require_quick_user()
    if redirect_response:
        return jsonify({"error": "unauthorized"}), 401
    _ensure_quick_schema()
    data = request.get_json(silent=True) or {}
    session_id = str(data.get("session_id") or "").strip()
    session = get_session(session_id, user_id=current_user["id"])
    if not session or not session.get("video_pk") or not session.get("video_id"):
        return _json_error("Quick short session not found.", 404)
    result = session.get("result") or {}
    clip_filename = str(result.get("clip_filename") or "").strip()
    if not clip_filename or not generation._short_exists(clip_filename):
        return _json_error("Short file could not be found.", 404)

    from app.video_shorts.services.media_access import authorize_plan_clip
    try:
        authorize_plan_clip(session["video_pk"], clip_filename)
    except (ValueError, TypeError):
        return _json_error("Clip does not belong to this plan and tenant.", 403)

    brand_id = session.get("brand_id")
    target = str(data.get("target") or "").strip().lower()
    mode = str(data.get("mode") or "now").strip().lower()
    if target not in {"youtube", "instagram"}:
        return _json_error("Choose where to publish first.")
    if mode not in {"now", "schedule"}:
        mode = "now"

    publish_at_value = str(data.get("publish_at") or "").strip()
    publish_at_iso = None
    if mode == "schedule":
        if not publish_at_value:
            return _json_error("Choose a schedule time first.")
        try:
            publish_at_iso = generation.local_to_utc_rfc3339(
                publish_at_value,
                (current_user or {}).get("time_zone") or generation.DEFAULT_TIME_ZONE,
            )
        except Exception:
            return _json_error("Enter a valid schedule time.")

    if target == "youtube" and not has_refresh_token(current_user["id"], brand_id=brand_id):
        return _json_error("Connect YouTube first.", 403, code="target_not_connected", target="youtube")
    if target == "instagram":
        try:
            instagram_creds = get_instagram_credentials(current_user["id"]) or {}
        except InstagramTokenStoreError:
            instagram_creds = {}
        if not instagram_creds or not generation._validate_instagram_connection(instagram_creds):
            return _json_error("Connect Instagram first.", 403, code="target_not_connected", target="instagram")

    title = (str(result.get("title") or session.get("clip_title") or "Short").strip()[:100] or "Short")
    description = str(result.get("description") or result.get("excerpt") or title).strip()[:5000]
    publish_payload = {
        "quick_session_id": session["id"],
        "video_pk": int(session["video_pk"]),
        "video_id": str(session["video_id"]),
        "brand_id": brand_id,
        "clip_filename": clip_filename,
        "title": title,
        "description": description,
        "target": target,
        "mode": mode,
        "publish_at_local": publish_at_value or None,
        "publish_at_iso": publish_at_iso,
    }
    if target == "youtube":
        from app.video_shorts.services.youtube_scheduling import schedule_youtube_upload, YouTubeScheduleLocked
        entries = generation._load_plan_entries(session["video_id"], video_pk=session["video_pk"])
        entry = next((item for item in entries if str(item.get("plan_index")) == "1"), {})
        try:
            scheduled = schedule_youtube_upload(
                video_path=clip_filename, title=title, description=description,
                publish_at=publish_at_iso, user_id=current_user["id"], brand_id=brand_id,
                video_pk=session["video_pk"], plan_index="1", publish_at_local=publish_at_value or None,
                async_immediate=True, quick_session_id=session["id"], existing_video_id=entry.get("yt_video_id"),
            )
        except YouTubeScheduleLocked as exc:
            return _json_error(str(exc), 409)
        generation._update_plan_entry_publish_state(
            video_pk=session["video_pk"], plan_index="1", filename=clip_filename,
            publish_status=scheduled["status"], publish_at_local=publish_at_value or None,
            publish_at_iso=publish_at_iso, title=title, description=description,
        )
        session = update_session(session["id"], status=STATUS_DONE if scheduled["status"] == "pending" else STATUS_PUBLISHING,
            publish_job_id=scheduled.get("job_id"), result={**result, "publish": {**scheduled, "target": target}})
        return jsonify(ok=True, session=_build_session_payload(session), job_id=scheduled.get("job_id"), cached=False)

    job_input_hash = sha256(
        (
            f"quick-publish:{current_user['id']}:{session['id']}:{clip_filename}:{target}:{mode}:{publish_at_iso or ''}"
        ).encode("utf-8")
    ).hexdigest()
    enqueue_result = enqueue_job(
        user_id=current_user["id"],
        job_type=JOB_TYPE_PUBLISH_SHORT,
        payload=publish_payload,
        input_hash=job_input_hash,
    )
    if enqueue_result.get("kind") == "concurrency_limit":
        return _json_error(
            "Finish your current short first — your plan runs one at a time.",
            429,
            code="concurrency_limit",
        )

    job = enqueue_result.get("job") or {}
    if enqueue_result.get("kind") == "cached":
        publish_result = job.get("result") or {}
        merged = {**result, "publish": publish_result}
        session = update_session(
            session["id"],
            status=STATUS_DONE,
            publish_job_id=job.get("id"),
            result=merged,
        )
        return jsonify(
            {
                "ok": True,
                "session": _build_session_payload(session),
                "job_id": job.get("id"),
                "cached": True,
            }
        )

    merged = {
        **result,
        "publish": {
            "target": target,
            "mode": mode,
            "status": "queued",
            "message": "Publishing… we'll notify you.",
        },
    }
    session = update_session(
        session["id"],
        status=STATUS_PUBLISHING,
        publish_job_id=job.get("id"),
        result=merged,
    )
    return jsonify({"ok": True, "session": _build_session_payload(session), "job_id": job.get("id"), "cached": False})
