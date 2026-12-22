import re
from app.video_shorts.services import tenant_media
import hashlib
from datetime import datetime, timezone
from pathlib import Path
import unicodedata
from zoneinfo import ZoneInfo

from flask import current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.services.auth_protection import RateLimitRule, check_rate_limits
from app.video_shorts.services.admin_operation_scope import request_admin_operation_scope
from app.video_shorts.services.brands import current_brand_id, ensure_brand_schema
from app.video_shorts.services.billing import STRIPE_PUBLISHABLE_KEY, stripe_is_configured
from app.video_shorts.pricing_catalog import DEFAULT_AUTOPILOT_OFFER, get_autopilot_plans
from app.video_shorts.services.db import (
    _ensure_video_crop_schema,
    get_db,
    get_db_readonly,
    ensure_channel_owner_schema,
    table_columns,
)
from app.video_shorts.services.media_utils import purge_source_cache_for_video
from app.video_shorts.services.media_access import short_card_media_urls as _short_card_media_urls
from app.video_shorts.services.ingestion_progress import (
    IMPORT_PROGRESS_MAX_AGE_HOURS,
    IMPORT_STALE_AFTER_MINUTES,
    get_video_ingestion_statuses,
)
from app.video_shorts.services.render_jobs import cancel_job, clear_done_job_cache_for_videos
from app.video_shorts.services.storage import get_media_storage
from app.video_shorts.services.user_events import track_event
from app.video_shorts.services.short_visibility import ready_generated_short_predicate
from app.video_shorts.services.free_tool_analytics import (
    is_actual_admin_request,
    is_internal_request,
    is_obvious_bot_request,
)
from app.video_shorts.services.user_preferences import load_user_bool_preference, save_user_bool_preference
from app.video_shorts.services.youtube_oauth import resolve_stored_token_owner_brand
from app.video_shorts.youtube_api import extract_video_id
from app.video_shorts.services.video_deletion import (
    VideoDeletionConflict,
    VideoDeletionNotFound,
    preview_video_deletion,
    request_video_deletion,
)

DEFAULT_TIME_ZONE = "America/Los_Angeles"
MUSIC_CHANNEL_NAME = "Music channel"
PODCAST_CHANNEL_NAME = "Podcast channel"
HIDE_MY_VIDEOS_COACHMARK_PREFERENCE_KEY = "hide_my_videos_coachmark"
RECENT_SHORTS_PAGE_SIZE = 20
SOURCES_OWNER_EMAILS = {
    "gokhansaltik@gmail.com",
}
SOURCES_OWNER_IDENTIFIERS = {
    "cevheriden",
}
VIDEOS_DIR = Path("app/video_shorts/static/videos")
SOURCE_VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")
SHORTS_DIR = Path("app/video_shorts/static/shorts")
PREVIEW_FRAME_CACHE_VERSION = "v3"
LEAD_FEED_EVENT_MAX_BODY_BYTES = 1024
LEAD_FEED_EVENT_RATE_LIMITS = [
    RateLimitRule(limit=60, window_seconds=60),
    RateLimitRule(limit=300, window_seconds=3600),
]
LEAD_FEED_EVENT_TYPES = {
    "lead_feed_view",
    "lead_feed_watch_start",
    "lead_feed_item_active",
    "lead_feed_card_seen",
    "lead_feed_trial_cta_click",
}
LEAD_FEED_ITEM_TYPES = {"short", "card_a", "card_b", "end_card"}
LEAD_FEED_CARD_TYPES = {"card_a", "card_b", "end_card"}


def _pseudo_channel_id(kind: str, user_id: str, brand_id: str | None) -> int:
    seed = f"{kind}:{user_id}:{brand_id or 'default'}"
    # Deterministic bigint-safe synthetic id for local pseudo channels.
    value = int(hashlib.sha1(seed.encode("utf-8")).hexdigest()[:15], 16)
    return 8_000_000_000_000_000 + (value % 999_999_999_999_999)


def _next_channel_id(conn) -> int:
    row = conn.execute("SELECT COALESCE(MAX(channel_id), 0) + 1 FROM youtube_channels").fetchone()
    try:
        return int(row[0]) if row else 1
    except Exception:
        return 1


def _format_channel_timestamp(value, tz_name: str) -> str:
    if not value:
        return ""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIME_ZONE)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local_dt = value.astimezone(tz)
    return local_dt.strftime("%Y-%m-%d %H:%M")


def _utc_iso(value) -> str:
    if not value:
        return ""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _format_elapsed_label(started_at, finished_at) -> str:
    if not started_at or not finished_at:
        return ""
    if isinstance(started_at, datetime) and isinstance(finished_at, datetime):
        seconds = max(0, int((finished_at - started_at).total_seconds()))
    else:
        return ""
    minutes, seconds = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _normalize_scope_label(value: str | None) -> str:
    normalized = unicodedata.normalize("NFKD", str(value or "").strip().lower())
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return "".join(ch for ch in ascii_only if ch.isalnum())


def _load_brand_scope_context(brand_id: str | None) -> tuple[str | None, str | None]:
    if not brand_id:
        return None, None
    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT owner_user_id, name
            FROM shorts_brands
            WHERE id = ?
            LIMIT 1
            """,
            [brand_id],
        ).fetchone()
        if not row:
            return None, None
        owner_user_id = str(row[0]).strip() if row[0] else None
        brand_name = str(row[1]).strip() if row[1] else None
        return owner_user_id, brand_name
    finally:
        conn.close()


def _preferred_brand_channel_ids(owner_user_id: str | None, brand_id: str | None) -> set[str] | None:
    owner_text = str(owner_user_id or "").strip()
    if not owner_text or not brand_id:
        return None
    brand_owner_user_id, brand_name = _load_brand_scope_context(brand_id)
    if not brand_owner_user_id or brand_owner_user_id != owner_text:
        return None
    conn = get_db_readonly()
    try:
        rows = conn.execute(
            """
            SELECT channel_id, channel_name
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND brand_id = ?
              AND COALESCE(is_active, true) = true
            ORDER BY channel_id
            """,
            [owner_text, brand_id],
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return set()
    if len(rows) == 1:
        return {str(rows[0][0])}
    brand_key = _normalize_scope_label(brand_name)
    if not brand_key:
        return {str(row[0]) for row in rows}
    scored: list[tuple[int, str]] = []
    for channel_id, channel_name in rows:
        channel_key = _normalize_scope_label(channel_name)
        score = 0
        if channel_key == brand_key:
            score = 100
        elif brand_key and channel_key and (brand_key in channel_key or channel_key in brand_key):
            score = 80
        scored.append((score, str(channel_id)))
    best_score = max((score for score, _channel_id in scored), default=0)
    if best_score <= 0:
        return {channel_id for _score, channel_id in scored}
    return {channel_id for score, channel_id in scored if score == best_score}


def _is_sources_owner(current_user) -> bool:
    email = str((current_user or {}).get("email") or "").strip().lower()
    username = str((current_user or {}).get("username") or "").strip().lower()
    if email in SOURCES_OWNER_EMAILS:
        return True
    for token in SOURCES_OWNER_IDENTIFIERS:
        if token and (token in email or token in username):
            return True
    return False


def _format_duration_label(seconds) -> str:
    try:
        total = int(round(float(seconds or 0)))
    except Exception:
        total = 0
    if total <= 0:
        return "—"
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_video_timestamp(value, tz_name: str) -> str:
    if not value:
        return "Unknown date"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIME_ZONE)
    dt_value = value
    if isinstance(value, str):
        normalized = value.replace("Z", "+00:00")
        try:
            dt_value = datetime.fromisoformat(normalized)
        except Exception:
            return value[:16]
    if getattr(dt_value, "tzinfo", None) is None:
        dt_value = dt_value.replace(tzinfo=timezone.utc)
    return dt_value.astimezone(tz).strftime("%b %-d, %Y")


def _resolve_source_video_public_url(video_id: str) -> str:
    clean_video_id = str(video_id or "").strip()
    if not clean_video_id:
        return ""
    candidates = [
        VIDEOS_DIR / f"{clean_video_id}.mp4",
        VIDEOS_DIR / f"{clean_video_id}.mov",
        VIDEOS_DIR / f"{clean_video_id}.mkv",
        VIDEOS_DIR / f"{clean_video_id}.webm",
    ]
    storage = get_media_storage()
    for candidate in candidates:
        key = f"videos/{candidate.name}"
        try:
            resolved = storage.resolve_local_or_s3(key, fallback_local_paths=[candidate])
        except Exception:
            continue
        if resolved.exists and resolved.public_url:
            return resolved.public_url
    return ""


def _cached_preview_frame_url(video_id: str) -> str:
    clean_video_id = str(video_id or "").strip()
    if not clean_video_id:
        return ""
    preview_path = SHORTS_DIR / "preview_frames" / f"{clean_video_id}_{PREVIEW_FRAME_CACHE_VERSION}.jpg"
    if not preview_path.exists():
        return ""
    try:
        rel_preview = preview_path.resolve().relative_to(SHORTS_DIR.parent.resolve())
    except Exception:
        return ""
    from app.video_shorts.services.media_access import preview_url
    return preview_url(video_id, preview_path.name)


def _visible_short_rows(conn, user_id, brand_id):
    """Single rendered-media rule for the strip and per-source table counts."""
    from flask import has_request_context
    cache = getattr(g, "vs_visible_short_rows", {}) if has_request_context() else {}
    scope = (user_id, brand_id)
    if scope in cache:
        return cache[scope]
    rows = conn.execute(
        """
        WITH scoped_generated AS MATERIALIZED (
            SELECT *
            FROM shorts_generated_videos
            WHERE user_id = ?
              AND brand_id IS NOT DISTINCT FROM ?
              AND NULLIF(trim(coalesce(clip_filename, '')), '') IS NOT NULL
              AND NULLIF(trim(coalesce(storage_file_key, '')), '') IS NOT NULL
        )
        SELECT
            gv.clip_filename,
            gv.generated_title,
            gv.generation_status,
            gv.publish_status,
            gv.youtube_video_id,
            gv.created_at,
            COALESCE(gv.youtube_published_at, gv.published_at),
            published_video.view_count,
            published_video.like_count,
            published_video.comment_count,
            source_video.id,
            render_asset.file_key,
            render_asset.file_path
        FROM scoped_generated gv
        JOIN shorts_storage_assets render_asset
          ON render_asset.file_key = gv.storage_file_key
         AND CAST(render_asset.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
         AND render_asset.brand_id IS NOT DISTINCT FROM gv.brand_id
         AND lower(coalesce(render_asset.status, 'active')) = 'active'
         AND render_asset.size_bytes > 0
        LEFT JOIN youtube_videos published_video
          ON published_video.video_id = gv.youtube_video_id
         AND published_video.owner_user_id = gv.user_id
         AND published_video.brand_id = gv.brand_id
        JOIN youtube_videos source_video
          ON source_video.video_id = gv.source_video_id
         AND source_video.owner_user_id = gv.user_id
         AND source_video.brand_id = gv.brand_id
         AND source_video.deleted_at IS NULL
        ORDER BY gv.created_at DESC
        """,
        [user_id, brand_id],
    ).fetchall()
    visible = []
    for row in rows:
        scoped = re.search(r"_v(\d+)\.mp4$", str(row[0]))
        if scoped and (row[10] is None or int(scoped[1]) != int(row[10])):
            continue
        if str(row[2] or "").lower() in {
            "pending",
            "queued",
            "processing",
            "rendering",
            "hidden",
        }:
            continue
        # The active asset row and positive recorded size are the durable media
        # inventory. Request paths must not verify that inventory over S3.
        visible.append(row)
    if has_request_context():
        cache[scope] = visible
        g.vs_visible_short_rows = cache
    return visible


def _short_counts_by_video(conn, user_id, brand_id):
    rows = conn.execute(
        """
        SELECT
            source_video.id,
            COUNT(*),
            COUNT(*) FILTER (
                WHERE lower(coalesce(gv.publish_status, '')) = 'published'
                   OR gv.youtube_published_at IS NOT NULL
                   OR gv.published_at IS NOT NULL
            )
        FROM shorts_generated_videos gv
        JOIN shorts_storage_assets render_asset
          ON render_asset.file_key = gv.storage_file_key
         AND CAST(render_asset.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
         AND render_asset.brand_id IS NOT DISTINCT FROM gv.brand_id
         AND lower(coalesce(render_asset.status, 'active')) = 'active'
         AND render_asset.size_bytes > 0
        JOIN youtube_videos source_video
          ON source_video.video_id = gv.source_video_id
         AND source_video.owner_user_id = gv.user_id
         AND source_video.brand_id IS NOT DISTINCT FROM gv.brand_id
         AND source_video.deleted_at IS NULL
        WHERE gv.user_id = ?
          AND gv.brand_id IS NOT DISTINCT FROM ?
          AND NULLIF(trim(coalesce(gv.clip_filename, '')), '') IS NOT NULL
          AND NULLIF(trim(coalesce(gv.storage_file_key, '')), '') IS NOT NULL
          AND lower(coalesce(gv.generation_status, '')) NOT IN
              ('pending', 'queued', 'processing', 'rendering', 'hidden')
        GROUP BY source_video.id
        """,
        [user_id, brand_id],
    ).fetchall()
    return {int(row[0]): [int(row[1] or 0), int(row[2] or 0)] for row in rows}


def _load_recent_short_cards(conn, user_id: str, brand_id: str | None, user_tz: str, *, limit: int, offset: int = 0, focus_video_pk: int | None = None) -> tuple[list[dict], bool]:
    if not brand_id:
        return [], False
    try:
        safe_limit = max(1, min(int(limit or RECENT_SHORTS_PAGE_SIZE), RECENT_SHORTS_PAGE_SIZE))
    except Exception:
        safe_limit = RECENT_SHORTS_PAGE_SIZE
    try:
        safe_offset = max(0, int(offset or 0))
    except Exception:
        safe_offset = 0
    all_rows = _visible_short_rows(conn, user_id, brand_id)
    if focus_video_pk:
        all_rows.sort(key=lambda row: 0 if row[10] is not None and int(row[10]) == focus_video_pk else 1)
    rows = all_rows[
        safe_offset:safe_offset + safe_limit + 1
    ]
    clip_names = [str(row[0] or "").strip() for row in rows if row[0]]
    stored_posters = {}
    if clip_names:
        placeholders = ", ".join("?" for _ in clip_names)
        poster_rows = conn.execute(
            f"""
            SELECT gv.clip_filename,
                   NULLIF(trim(gv.raw_plan_entry_json->>'poster_filename'), '')
            FROM shorts_generated_videos gv
            JOIN shorts_storage_assets poster_asset
              ON poster_asset.file_key = 'shorts/posters/' ||
                   NULLIF(trim(gv.raw_plan_entry_json->>'poster_filename'), '')
             AND CAST(poster_asset.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
             AND poster_asset.brand_id IS NOT DISTINCT FROM gv.brand_id
             AND lower(coalesce(poster_asset.status, 'active')) = 'active'
             AND poster_asset.size_bytes > 0
            WHERE CAST(gv.user_id AS VARCHAR) = ?
              AND gv.brand_id IS NOT DISTINCT FROM ?
              AND gv.clip_filename IN ({placeholders})
            """,
            [str(user_id), brand_id, *clip_names],
        ).fetchall()
        stored_posters = {
            str(row[0]): str(row[1])
            for row in poster_rows
            if row[0] and row[1]
        }
    has_more = len(rows) > safe_limit
    cards = []
    for row in rows[:safe_limit]:
        clip_filename = str(row[0] or "").strip()
        generation_status = str(row[2] or "").strip().lower()
        publish_status = str(row[3] or "").strip().lower()
        youtube_video_id = str(row[4] or "").strip()
        published_at = row[6]
        is_published = publish_status == "published" or bool(published_at)
        is_preparing = not is_published and (
            not clip_filename or generation_status in {"queued", "pending", "processing", "rendering"}
        )
        if is_published:
            status_label, status_class = "Published", "published"
        elif is_preparing:
            status_label, status_class = "Preparing", "preparing"
        else:
            status_label, status_class = "Ready", "ready"

        metric_values = [row[7], row[8], row[9]]
        has_real_metrics = is_published and bool(youtube_video_id) and any(value is not None for value in metric_values)
        poster_filename = stored_posters.get(clip_filename, "")
        physical_storage_key = tenant_media.storage_location(row[12])["storage_key"]
        video_url, poster_url = _short_card_media_urls(
            clip_filename,
            str(user_id),
            brand_id,
            poster_filename,
            storage_file_key=physical_storage_key,
        )
        if has_real_metrics:
            meta_label = "Published " + _format_video_timestamp(published_at, user_tz)
        elif is_preparing:
            meta_label = "Being prepared..."
        elif is_published:
            meta_label = "Published " + _format_video_timestamp(published_at, user_tz)
        else:
            meta_label = "Prepared " + _format_video_timestamp(row[5], user_tz)
        source_video_pk = int(row[10]) if row[10] is not None else None
        cards.append(
            {
                "title": str(row[1] or "").strip() or "Untitled short",
                "status_label": status_label,
                "status_class": status_class,
                "video_url": video_url,
                "poster_url": poster_url,
                "meta_label": meta_label,
                "has_real_metrics": has_real_metrics,
                "view_count": int(row[7] or 0),
                "like_count": int(row[8] or 0),
                "comment_count": int(row[9] or 0),
                "source_video_pk": source_video_pk,
                "editor_url": url_for("video_shorts_bp.generate_short", video_pk=source_video_pk) if source_video_pk else "",
            }
        )
    return cards, has_more


def _delete_source_video_media(video_id: str, *, conn, excluding_pks=()) -> bool:
    return tenant_media.delete_source_media(conn, video_id, excluding_pks=excluding_pks)


def _delete_short_media(filename: str, *, video_pk=None, owner_user_id=None, brand_id=None) -> None:
    from app.video_shorts.routes.generation import _delete_short_media as delete_media
    delete_media(filename, video_pk=video_pk, owner_user_id=owner_user_id, brand_id=brand_id)


def _video_status_payload(download_status: str | None, transcript_status: str | None, short_count: int) -> dict:
    download_value = str(download_status or "").strip().lower()
    transcript_value = str(transcript_status or "").strip().lower()
    transcript_ready = transcript_value in {"done", "ready", "completed", "ok"}
    transcript_pending = transcript_value == "pending"
    download_pending_without_transcript = download_value == "pending" and not transcript_ready and not transcript_value
    if short_count > 0:
        label = "Has shorts"
        tone = "success"
        filter_key = "has_shorts"
    elif transcript_ready:
        label = "Ready"
        tone = "ready"
        filter_key = "ready"
    elif transcript_pending or download_pending_without_transcript:
        label = "Transcribing"
        tone = "info"
        filter_key = "transcribing"
    else:
        label = "No shorts"
        tone = "muted"
        filter_key = "no_shorts"
    return {
        "label": label,
        "tone": tone,
        "filter_key": filter_key,
        "is_transcribing": transcript_pending or download_pending_without_transcript,
        "transcript_ready": transcript_ready,
    }


def _current_user_is_pending_autopilot_lead(current_user: dict, brand_id: str | None) -> bool:
    if not current_user or not brand_id:
        return False
    if str(current_user.get("service_mode") or "").strip().lower() == "autopilot":
        return False
    if str(current_user.get("pending_service_intent") or "").strip().lower() != "autopilot":
        return False

    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT 1
            FROM autopilot_leads
            WHERE CAST(user_id AS VARCHAR) = ?
              AND CAST(brand_id AS VARCHAR) = ?
              AND converted_at IS NULL
            LIMIT 1
            """,
            [current_user["id"], brand_id],
        ).fetchone()
        return bool(row)
    finally:
        conn.close()


def _load_current_lead_feed_tracking_context(
    current_user: dict,
    brand_id: str | None,
    *,
    require_unconverted: bool = True,
) -> dict:
    if not current_user or not brand_id:
        return {}

    conn = get_db_readonly()
    try:
        row = conn.execute(
            """
            SELECT
                l.id,
                (
                    SELECT sl.id
                    FROM short_share_links sl
                    WHERE CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
                    ORDER BY sl.created_at DESC NULLS LAST, sl.id DESC
                    LIMIT 1
                ) AS share_link_id,
                (
                    SELECT sl.token
                    FROM short_share_links sl
                    WHERE CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
                    ORDER BY sl.created_at DESC NULLS LAST, sl.id DESC
                    LIMIT 1
                ) AS share_link_token
            FROM autopilot_leads l
            WHERE CAST(l.user_id AS VARCHAR) = ?
              AND CAST(l.brand_id AS VARCHAR) = ?
              AND (? = FALSE OR l.converted_at IS NULL)
            ORDER BY l.created_at DESC NULLS LAST, l.id DESC
            LIMIT 1
            """,
            [current_user["id"], brand_id, require_unconverted],
        ).fetchone()
        if not row:
            return {}
        return {
            "autopilot_lead_id": str(row[0] or "").strip(),
            "share_link_id": str(row[1] or "").strip(),
            "share_link_token": str(row[2] or "").strip(),
            "brand_id": str(brand_id or "").strip(),
        }
    finally:
        conn.close()


def _lead_feed_yes_intent_exists(conn, share_link_id: str) -> bool:
    normalized_share_link_id = str(share_link_id or "").strip()
    if not normalized_share_link_id or not table_columns(conn, "user_events"):
        return False
    if getattr(conn, "backend_name", "") == "postgres":
        share_link_expr = "COALESCE(user_events.metadata->>'share_link_id', '')"
    else:
        share_link_expr = "COALESCE(json_extract_string(user_events.metadata, '$.share_link_id'), '')"
    return bool(
        conn.execute(
            f"""
            SELECT 1
            FROM user_events
            WHERE event_name = 'share_yes_intent'
              AND {share_link_expr} = ?
            LIMIT 1
            """,
            [normalized_share_link_id],
        ).fetchone()
    )


def _normalize_lead_feed_device_type(value) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"mobile", "desktop", "tablet"}:
        return normalized
    return ""


def _normalize_lead_feed_item_type(value) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in LEAD_FEED_ITEM_TYPES:
        return normalized
    return ""


def _normalize_lead_feed_item_index(value):
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return None
    return numeric if numeric >= 0 else None


def _normalize_lead_feed_source(value) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in {"sticky_bar", "card"} else ""


def _load_ready_lead_feed_rows(conn, *, user_id: str, brand_id: str, share_link_id: str = ""):
    normalized_share_link_id = str(share_link_id or "").strip()
    share_source_join = ""
    share_source_where = ""
    query_params = [user_id, brand_id]
    if normalized_share_link_id:
        share_source_join = """
            JOIN short_share_links feed_share_link
              ON CAST(feed_share_link.id AS VARCHAR) = ?
            JOIN shorts_generated_videos feed_anchor
              ON CAST(feed_anchor.id AS BIGINT) = CAST(feed_share_link.generated_video_id AS BIGINT)
        """
        share_source_where = """
              AND CAST(gv.source_video_id AS VARCHAR) = CAST(feed_anchor.source_video_id AS VARCHAR)
        """
        query_params = [normalized_share_link_id, user_id, brand_id]
    ready_short_sql = ready_generated_short_predicate("gv", "render_asset")
    return conn.execute(
        f"""
        SELECT
            gv.id,
            gv.clip_filename,
            gv.generated_title,
            gv.created_at,
            CASE
                WHEN poster_asset.file_key IS NOT NULL
                THEN NULLIF(trim(gv.raw_plan_entry_json->>'poster_filename'), '')
                ELSE NULL
            END
        FROM shorts_generated_videos gv
        {share_source_join}
        JOIN shorts_storage_assets render_asset
          ON render_asset.file_key = gv.storage_file_key
         AND CAST(render_asset.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
         AND render_asset.brand_id IS NOT DISTINCT FROM gv.brand_id
        LEFT JOIN shorts_storage_assets poster_asset
          ON poster_asset.file_key = 'shorts/posters/' ||
               NULLIF(trim(gv.raw_plan_entry_json->>'poster_filename'), '')
         AND CAST(poster_asset.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
         AND poster_asset.brand_id IS NOT DISTINCT FROM gv.brand_id
         AND lower(coalesce(poster_asset.status, 'active')) = 'active'
         AND poster_asset.size_bytes > 0
        WHERE CAST(gv.user_id AS VARCHAR) = ?
          AND CAST(gv.brand_id AS VARCHAR) = ?
          {share_source_where}
          AND {ready_short_sql}
        ORDER BY gv.created_at ASC, gv.id ASC
        """,
        query_params,
    ).fetchall()


@video_shorts_bp.route("/lead-feed", methods=["GET"])
def lead_feed_page():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))

    brand_id = current_brand_id()
    if not _current_user_is_pending_autopilot_lead(current_user, brand_id):
        return redirect(url_for("video_shorts_bp.my_videos_page"))
    tracking_context = _load_current_lead_feed_tracking_context(current_user, brand_id)

    yes_intent_confirmed = False
    share_link_id = str(tracking_context.get("share_link_id") or "").strip()
    conn = get_db_readonly()
    try:
        yes_intent_confirmed = _lead_feed_yes_intent_exists(
            conn, tracking_context.get("share_link_id", "")
        )
        rows = _load_ready_lead_feed_rows(
            conn,
            user_id=str(current_user["id"]),
            brand_id=str(brand_id),
            share_link_id=share_link_id,
        )
    finally:
        conn.close()

    shorts = []
    for row in rows:
        clip_filename = str(row[1] or "").strip()
        video_url, poster_url = _short_card_media_urls(
            clip_filename,
            str(current_user["id"]),
            brand_id,
            str(row[4] or "").strip(),
        )
        if not video_url:
            continue
        shorts.append(
            {
                "id": str(row[0] or "").strip(),
                "title": str(row[2] or "").strip() or "Your Short",
                "video_url": video_url,
                "poster_url": poster_url,
            }
        )

    return render_template(
        "lead_feed.html",
        shorts=shorts,
        first_short=shorts[0] if shorts else None,
        stripe_ready=stripe_is_configured(),
        stripe_publishable_key=STRIPE_PUBLISHABLE_KEY,
        my_videos_url=url_for("video_shorts_bp.my_videos_page"),
        autopilot_confirmation_url=url_for("video_shorts_bp.autopilot_confirmation_page"),
        lead_feed_event_url=url_for("video_shorts_bp.lead_feed_event"),
        yes_intent_event_url=(
            url_for("public_short_watch_event_alias", token=tracking_context["share_link_token"])
            if tracking_context.get("share_link_token")
            else ""
        ),
        lead_feed_tracking=tracking_context,
        yes_intent_confirmed=yes_intent_confirmed,
        admin_preview=is_actual_admin_request(current_user),
        autopilot_plan=get_autopilot_plans(DEFAULT_AUTOPILOT_OFFER)[0],
    )


@video_shorts_bp.route("/lead-feed/event", methods=["POST"])
def lead_feed_event():
    if int(request.content_length or 0) > LEAD_FEED_EVENT_MAX_BODY_BYTES:
        return ("", 204)

    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return ("", 204)

    brand_id = current_brand_id()
    tracking_context = _load_current_lead_feed_tracking_context(
        current_user,
        brand_id,
        require_unconverted=False,
    )
    if not tracking_context.get("autopilot_lead_id"):
        return ("", 204)

    key_parts = [
        str(current_user.get("id") or ""),
        str(brand_id or ""),
        request.headers.get("X-Forwarded-For", ""),
        request.remote_addr or "",
    ]
    allowed, _retry_after = check_rate_limits("lead-feed-event", key_parts, LEAD_FEED_EVENT_RATE_LIMITS)
    if not allowed:
        return ("", 204)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return ("", 204)

    event_name = str(payload.get("event_name") or "").strip().lower()
    if event_name not in LEAD_FEED_EVENT_TYPES:
        return ("", 204)

    metadata = {
        "brand_id": tracking_context["brand_id"],
        "autopilot_lead_id": tracking_context["autopilot_lead_id"],
    }
    is_bot = is_obvious_bot_request()
    metadata["is_bot"] = is_bot
    metadata["is_internal"] = is_internal_request(current_user) or is_bot
    if tracking_context.get("share_link_id"):
        metadata["share_link_id"] = tracking_context["share_link_id"]

    device_type = _normalize_lead_feed_device_type(payload.get("device_type"))
    if device_type:
        metadata["device_type"] = device_type

    source = _normalize_lead_feed_source(payload.get("source"))
    if source:
        metadata["source"] = source

    item_type = _normalize_lead_feed_item_type(payload.get("item_type"))
    item_index = _normalize_lead_feed_item_index(payload.get("item_index"))
    if item_type:
        metadata["item_type"] = item_type
    if item_index is not None:
        metadata["item_index"] = item_index
        metadata["item_position"] = item_index + 1

    if event_name == "lead_feed_card_seen":
        card_type = _normalize_lead_feed_item_type(payload.get("card_type") or item_type)
        if card_type not in LEAD_FEED_CARD_TYPES:
            return ("", 204)
        metadata["card_type"] = card_type
    elif event_name in {"lead_feed_item_active", "lead_feed_trial_cta_click"} and not item_type:
        return ("", 204)

    short_id = str(payload.get("short_id") or "").strip()
    track_event(
        current_user["id"],
        event_name,
        short_id=short_id or None,
        metadata=metadata,
    )
    return ("", 204)


@video_shorts_bp.route("/autopilot-confirmation", methods=["GET"])
def autopilot_confirmation_page():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))

    is_autopilot = str(current_user.get("service_mode") or "").strip().lower() == "autopilot"
    should_show = bool(session.pop("vs_show_autopilot_confirmation", False)) and is_autopilot
    if not should_show:
        return redirect(url_for("video_shorts_bp.my_videos_page"))

    return render_template(
        "autopilot_confirmation.html",
        my_videos_url=url_for("video_shorts_bp.my_videos_page"),
    )


@video_shorts_bp.route("/my-videos", methods=["GET"])
def my_videos_page():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))

    brand_id = current_brand_id()
    focus_video_pk = None
    notification = str(request.args.get("notification") or "").strip()
    if notification:
        conn = get_db_readonly()
        try:
            binding = conn.execute(
                """
                SELECT CAST(n.brand_id AS VARCHAR), n.video_pk
                FROM autopilot_customer_video_notifications n
                JOIN youtube_videos v ON v.id = n.video_pk
                  AND CAST(v.owner_user_id AS VARCHAR) = CAST(n.owner_user_id AS VARCHAR)
                  AND v.brand_id IS NOT DISTINCT FROM n.brand_id
                  AND v.deleted_at IS NULL
                WHERE n.click_token = ?
                  AND CAST(n.owner_user_id AS VARCHAR) = CAST(? AS VARCHAR)
                  AND NULLIF(trim(coalesce(n.error, '')), '') IS NULL
                ORDER BY n.sent_at DESC LIMIT 1
                """, [notification, current_user["id"]],
            ).fetchone()
        finally:
            conn.close()
        if binding:
            brand_id = str(binding[0])
            session["vs_brand_id"] = brand_id
            focus_video_pk = int(binding[1])
    return render_my_videos_page_for_user(
        current_user=current_user,
        brand_id=brand_id,
        extra_context={"focus_video_pk": focus_video_pk},
    )


MY_VIDEOS_NEXT_STEP_EVENTS = {
    "welcome_card_view",
    "welcome_card_dismiss",
    "yt_banner_view",
    "yt_banner_click",
    "password_modal_view",
    "password_modal_skip",
    "schedule_connect_prompt_view",
    "schedule_connect_click",
}


def _password_modal_visibility(
    *, has_password: bool, has_google_login: bool, is_direct_customer_view: bool,
    magic_link_session: bool, seen_this_session: bool,
) -> tuple[bool, bool]:
    available = bool(is_direct_customer_view and not has_password and not has_google_login)
    auto_open = bool(available and magic_link_session and not seen_this_session)
    return available, auto_open


def _suppress_coachmark_for_magic_link_account(
    *, has_password: bool, has_google_login: bool, magic_link_session: bool
) -> bool:
    return bool(magic_link_session and not has_password and not has_google_login)


@video_shorts_bp.route("/my-videos/next-step-event", methods=["POST"])
def my_videos_next_step_event():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(ok=False), 401
    if is_obvious_bot_request():
        return ("", 204)
    payload = request.get_json(silent=True) or {}
    event_name = str(payload.get("event_name") or "").strip().lower()
    if event_name not in MY_VIDEOS_NEXT_STEP_EVENTS:
        return jsonify(ok=False), 400
    source = str(payload.get("source") or "my_videos").strip().lower()
    if source not in {"my_videos", "modal", "header_link", "generate"}:
        source = "my_videos"
    event_user_id = current_user["id"]
    operation_scope = request_admin_operation_scope()
    if (
        operation_scope
        and str(current_user.get("role") or "").strip().lower() == "admin"
        and operation_scope.get("workspace_kind") == "customer"
    ):
        event_user_id = operation_scope["owner_user_id"]
    track_event(
        event_user_id,
        event_name,
        metadata={"source": source, "is_internal": bool(is_internal_request())},
    )
    return ("", 204)


def _my_videos_lead_source_visibility_clause(conn) -> str:
    """Keep discovery sources hidden until their lead converts or says YES."""
    if getattr(conn, "backend_name", "") == "postgres":
        share_link_expr = "COALESCE(yes_event.metadata->>'share_link_id', '')"
        internal_expr = "lower(COALESCE(yes_event.metadata->>'is_internal', 'false'))"
        bot_expr = "lower(COALESCE(yes_event.metadata->>'is_bot', 'false'))"
    else:
        share_link_expr = "COALESCE(json_extract_string(yes_event.metadata, '$.share_link_id'), '')"
        internal_expr = "lower(COALESCE(json_extract_string(yes_event.metadata, '$.is_internal'), 'false'))"
        bot_expr = "lower(COALESCE(json_extract_string(yes_event.metadata, '$.is_bot'), 'false'))"

    return f"""
        (
            EXISTS (
                SELECT 1
                FROM autopilot_leads visible_lead
                WHERE visible_lead.first_video_id = v.id
                  AND (
                    visible_lead.converted_at IS NOT NULL
                    OR EXISTS (
                        SELECT 1
                        FROM short_share_links yes_link
                        JOIN user_events yes_event
                          ON yes_event.event_name = 'share_yes_intent'
                         AND {share_link_expr} = CAST(yes_link.id AS VARCHAR)
                        WHERE CAST(yes_link.autopilot_lead_id AS VARCHAR) = CAST(visible_lead.id AS VARCHAR)
                          AND {internal_expr} NOT IN ('true', '1', 'yes', 'on')
                          AND {bot_expr} NOT IN ('true', '1', 'yes', 'on')
                    )
                  )
            )
            OR (
              (v.channel_id IS NULL OR lower(coalesce(c.channel_url, '')) = 'local://uploads')
              AND NOT EXISTS (
                  SELECT 1
                  FROM autopilot_leads hidden_lead
                  WHERE hidden_lead.first_video_id = v.id
                    AND hidden_lead.converted_at IS NULL
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM discovery_leads hidden_discovery
                  WHERE hidden_discovery.promoted_source_video_id = v.id
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM shorts_render_jobs hidden_discovery_job
                  WHERE hidden_discovery_job.payload_json ->> 'video_pk' = CAST(v.id AS VARCHAR)
                    AND lower(coalesce(hidden_discovery_job.payload_json ->> 'job_origin', '')) = 'discovery_demo'
              )
            )
        )
    """


def render_my_videos_page_for_user(
    *,
    current_user,
    brand_id,
    template_name="my_videos.html",
    extra_context=None,
    item_url_builder=None,
):
    user_tz = current_user.get("time_zone") or DEFAULT_TIME_ZONE
    search_query = (request.args.get("q") or "").strip()
    focus_video_pk = (extra_context or {}).get("focus_video_pk")

    conn = get_db_readonly()
    params = [current_user["id"]]
    where_clauses = [
        "v.owner_user_id = ?",
        "v.deleted_at IS NULL",
        _my_videos_lead_source_visibility_clause(conn),
    ]
    if brand_id:
        where_clauses.append("v.brand_id = ?")
        params.append(brand_id)
    else:
        where_clauses.append("v.brand_id IS NULL")
    if search_query:
        where_clauses.append("lower(coalesce(v.title, '')) LIKE ?")
        params.append(f"%{search_query.lower()}%")
    where_sql = " AND ".join(where_clauses)
    rows = conn.execute(
        f"""
        SELECT
            v.id,
            v.video_id,
            v.title,
            v.thumbnail_url,
            v.duration_seconds,
            v.download_status,
            v.transcript_status,
            COALESCE(
                v.downloaded_at,
                v.created_at,
                latest_session.created_at,
                v.published_at
            ) AS added_at,
            c.channel_name,
            v.channel_id,
            c.channel_url,
            v.video_url,
            0 AS short_count,
            0 AS published_count,
            EXISTS (
                SELECT 1
                FROM youtube_transcripts t
                WHERE t.video_id = v.video_id
            ) AS transcript_exists,
            COALESCE(latest_session.status, '') AS latest_session_status,
            (active_job.id IS NOT NULL) AS has_active_source_job,
            active_job.started_at AS active_source_job_started_at,
            active_job.attempts AS active_source_job_attempts,
            active_job.max_attempts AS active_source_job_max_attempts,
            completed_job.started_at AS completed_source_job_started_at,
            completed_job.finished_at AS completed_source_job_finished_at,
            completed_job.attempts AS completed_source_job_attempts,
            completed_job.max_attempts AS completed_source_job_max_attempts,
            (stale_job.id IS NOT NULL) AS has_stale_source_job
        FROM youtube_videos v
        LEFT JOIN youtube_channels c ON c.channel_id = v.channel_id
        LEFT JOIN LATERAL (
            SELECT qs.created_at, qs.status
            FROM shorts_quick_sessions qs
            WHERE qs.video_pk = v.id
            ORDER BY qs.created_at DESC
            LIMIT 1
        ) latest_session ON TRUE
        LEFT JOIN LATERAL (
            SELECT j.id, j.started_at, j.attempts, j.max_attempts
            FROM shorts_render_jobs j
            WHERE (
                    j.type IN ('normalize_upload', 'transcribe_upload', 'ingest_youtube', 'auto_suggest_render')
                    OR (
                        j.type = 'render_short'
                        AND (
                            lower(coalesce(j.payload_json ->> 'job_origin', '')) IN ('auto', 'auto_suggest')
                            OR lower(coalesce(j.payload_json ->> 'auto_suggest_default', '')) IN ('true', '1', 'yes')
                        )
                    )
                  )
              AND j.status IN ('queued', 'processing', 'running', 'claimed')
              AND j.payload_json ->> 'video_pk' = CAST(v.id AS VARCHAR)
              AND CAST(j.user_id AS VARCHAR) = CAST(v.owner_user_id AS VARCHAR)
              AND coalesce(j.payload_json ->> 'brand_id', '') = coalesce(CAST(v.brand_id AS VARCHAR), '')
              AND lower(coalesce(j.payload_json ->> 'job_origin', '')) <> 'discovery_demo'
              AND j.created_at >= CURRENT_TIMESTAMP - INTERVAL '{IMPORT_PROGRESS_MAX_AGE_HOURS} hours'
            ORDER BY j.created_at DESC
            LIMIT 1
        ) active_job ON TRUE
        LEFT JOIN LATERAL (
            SELECT j.started_at, j.finished_at, j.attempts, j.max_attempts
            FROM shorts_render_jobs j
            WHERE j.type IN ('normalize_upload', 'transcribe_upload', 'ingest_youtube')
              AND j.status = 'done'
              AND j.payload_json ->> 'video_pk' = CAST(v.id AS VARCHAR)
            ORDER BY j.finished_at DESC NULLS LAST, j.created_at DESC
            LIMIT 1
        ) completed_job ON TRUE
        LEFT JOIN LATERAL (
            SELECT j.id
            FROM shorts_render_jobs j
            WHERE (
                    j.type IN ('normalize_upload', 'transcribe_upload', 'ingest_youtube', 'auto_suggest_render')
                    OR (
                        j.type = 'render_short'
                        AND (
                            lower(coalesce(j.payload_json ->> 'job_origin', '')) IN ('auto', 'auto_suggest')
                            OR lower(coalesce(j.payload_json ->> 'auto_suggest_default', '')) IN ('true', '1', 'yes')
                        )
                    )
                  )
              AND j.status IN ('queued', 'processing', 'running', 'claimed')
              AND j.payload_json ->> 'video_pk' = CAST(v.id AS VARCHAR)
              AND CAST(j.user_id AS VARCHAR) = CAST(v.owner_user_id AS VARCHAR)
              AND coalesce(j.payload_json ->> 'brand_id', '') = coalesce(CAST(v.brand_id AS VARCHAR), '')
              AND lower(coalesce(j.payload_json ->> 'job_origin', '')) <> 'discovery_demo'
              AND j.created_at < CURRENT_TIMESTAMP - INTERVAL '{IMPORT_PROGRESS_MAX_AGE_HOURS} hours'
              AND coalesce(j.updated_at, j.created_at) < CURRENT_TIMESTAMP - INTERVAL '{IMPORT_STALE_AFTER_MINUTES} minutes'
            ORDER BY j.created_at DESC
            LIMIT 1
        ) stale_job ON TRUE
        WHERE {where_sql}
        ORDER BY added_at DESC NULLS LAST, v.id DESC
        """,
        params,
    ).fetchall()
    if focus_video_pk:
        rows.sort(key=lambda row: 0 if int(row[0]) == int(focus_video_pk) else 1)

    is_autopilot = str(current_user.get("service_mode") or "").strip().lower() == "autopilot"
    is_pending_autopilot_lead = (
        str(current_user.get("pending_service_intent") or "").strip().lower() == "autopilot"
        and not is_autopilot
    )
    show_autopilot_framing = is_autopilot or is_pending_autopilot_lead
    is_direct_customer_view = item_url_builder is None and not (extra_context or {}).get("show_customer_notify")
    credential_row = conn.execute(
        "SELECT password_hash, google_sub FROM shorts_users WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR) LIMIT 1",
        [current_user["id"]],
    ).fetchone()
    has_password = bool(credential_row and str(credential_row[0] or "").strip())
    has_google_login = bool(credential_row and str(credential_row[1] or "").strip())
    password_modal_available, password_modal_auto_open = _password_modal_visibility(
        has_password=has_password,
        has_google_login=has_google_login,
        is_direct_customer_view=is_direct_customer_view,
        magic_link_session=bool(session.get("vs_magic_link_session")),
        seen_this_session=bool(session.get("vs_password_modal_seen")),
    )
    password_modal_auto_open = bool(
        password_modal_auto_open
        or (password_modal_available and request.args.get("setup_password") == "1")
    )
    if password_modal_auto_open:
        session["vs_password_modal_seen"] = True
    password_modal_error = str(session.pop("vs_password_modal_error", "") or "")
    display_name = str(current_user.get("name") or current_user.get("email") or "").strip()
    password_modal_first_name = display_name.split()[0] if display_name else ""
    is_new_autopilot_customer = False
    autopilot_has_shorts = False
    recent_shorts = []
    recent_shorts_has_more = False
    if show_autopilot_framing and brand_id:
        new_autopilot_row = conn.execute(
            """
            SELECT 1
            FROM shorts_users
            WHERE CAST(id AS VARCHAR) = ?
              AND service_mode_chosen_at >= CURRENT_TIMESTAMP - INTERVAL '7 days'
            """,
            [current_user["id"]],
        ).fetchone()
        is_new_autopilot_customer = bool(new_autopilot_row) or is_pending_autopilot_lead
        autopilot_has_shorts = bool(
            _visible_short_rows(conn, current_user["id"], brand_id)
        )
        active_short_job = conn.execute(
            """
            SELECT 1
            FROM shorts_render_jobs
            WHERE CAST(user_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND coalesce(payload_json ->> 'brand_id', '') = ?
              AND type IN ('render_short', 'auto_suggest_render')
              AND status IN ('queued', 'processing', 'running', 'claimed')
            LIMIT 1
            """,
            [current_user["id"], str(brand_id)],
        ).fetchone()
        autopilot_has_shorts = autopilot_has_shorts or bool(active_short_job)
    short_counts = {}
    # The carousel is non-critical first-paint content. Its existing JSON route
    # loads it after the library HTML is delivered.
    recent_shorts_has_more = bool(brand_id)
    conn.close()

    videos = []
    for row in rows:
        item = {
            "id": row[0],
            "video_id": row[1],
            "title": row[2] or "Untitled video",
            "thumbnail_url": row[3] or "",
            # Source thumbnails are DB URLs. Uploaded sources without one use
            # the stable placeholder instead of filesystem/DB probes per row.
            "preview_image_url": "",
            "duration_label": _format_duration_label(row[4]),
            "download_status": row[5] or "",
            "transcript_status": row[6] or "",
            "added_at_label": _format_video_timestamp(row[7], user_tz),
            "added_at_iso": row[7].isoformat() if row[7] and hasattr(row[7], "isoformat") else (str(row[7]) if row[7] else ""),
            "channel_name": row[8] or "",
            "channel_id": row[9],
            "channel_url": row[10] or "",
            "video_url": row[11] or "",
            "short_count": short_counts.get(int(row[0]), [0, 0])[0],
            "published_count": short_counts.get(int(row[0]), [0, 0])[1],
        }
        item["source_kind"] = "url" if row[9] is None else "upload"
        item["source_label"] = "From URL" if item["source_kind"] == "url" else "Uploaded"
        item["source_href"] = (
            f"https://www.youtube.com/watch?v={item['video_id']}"
            if item["source_kind"] == "url" and item["video_id"]
            else item["video_url"] if str(item["video_url"]).startswith(("http://", "https://"))
            else ""
        )
        # A completed transcript is the durable editing signal. Older rows can
        # retain a failed download status after a successful transcript/clip run.
        item["is_ready_for_editing"] = (
            str(item["transcript_status"]).strip().lower() == "done" and bool(row[14])
        )
        item["is_processing"] = bool(row[16])
        item["show_import_card"] = item["is_processing"]
        active_started_at = row[17]
        active_attempts = int(row[18] or 0)
        active_max_attempts = int(row[19] or 0)
        item["processing_started_at_iso"] = _utc_iso(active_started_at)
        item["processing_attempt_label"] = (
            f"attempt {active_attempts}/{active_max_attempts}" if active_attempts and active_max_attempts else ""
        )
        completed_started_at = row[20]
        completed_finished_at = row[21]
        completed_attempts = int(row[22] or 0)
        completed_max_attempts = int(row[23] or 0)
        completed_elapsed = _format_elapsed_label(completed_started_at, completed_finished_at)
        completed_attempt_label = (
            f"attempt {completed_attempts}/{completed_max_attempts}"
            if completed_attempts and completed_max_attempts
            else ""
        )
        item["ready_detail_label"] = " · ".join(
            part for part in [
                f"completed in {completed_elapsed}" if completed_elapsed else "",
                completed_attempt_label,
            ] if part
        )
        item["has_stale_import_job"] = bool(row[24])
        item["is_failed"] = not item["is_ready_for_editing"] and not item["is_processing"] and (
            str(item["download_status"]).strip().lower() in {"download_failed", "failed"}
            or str(row[15]).strip().lower() == "failed"
        )
        if item["has_stale_import_job"]:
            item["status_filter"] = "failed"
        elif item["is_ready_for_editing"]:
            item["status_filter"] = "ready"
        elif item["is_failed"]:
            item["status_filter"] = "failed"
        else:
            item["status_filter"] = "processing"
        item["thumb_fallback"] = (item["title"][:1] or "V").upper()
        item["open_url"] = url_for("video_shorts_bp.generate_short", video_pk=item["id"])
        item["retry_url"] = url_for("video_shorts_bp.retry_my_video_processing", video_pk=item["id"])
        item["update_title_url"] = url_for("video_shorts_bp.update_my_video_title", video_pk=item["id"])
        item["delete_summary_url"] = url_for("video_shorts_bp.my_video_delete_summary", video_pk=item["id"])
        item["delete_url"] = url_for("video_shorts_bp.delete_my_video", video_pk=item["id"])
        if item_url_builder:
            item.update(item_url_builder(item) or {})
        videos.append(item)

    context = dict(
        videos=videos,
        video_count=len(videos),
        is_autopilot=is_autopilot,
        is_pending_autopilot_lead=is_pending_autopilot_lead,
        show_autopilot_framing=show_autopilot_framing,
        is_new_autopilot_customer=is_new_autopilot_customer,
        autopilot_has_shorts=autopilot_has_shorts,
        password_modal_available=password_modal_available,
        password_modal_auto_open=password_modal_auto_open,
        password_modal_error=password_modal_error,
        password_modal_first_name=password_modal_first_name,
        password_saved=bool(request.args.get("password_saved")),
        welcome_password_url=url_for("video_shorts_bp.set_welcome_card_password"),
        welcome_google_url=url_for(
            "video_shorts_bp.google_login",
            link="password_modal",
            next=url_for("video_shorts_bp.my_videos_page"),
        ),
        my_videos_next_step_event_url=url_for("video_shorts_bp.my_videos_next_step_event"),
        recent_shorts=recent_shorts,
        recent_shorts_has_more=recent_shorts_has_more,
        recent_shorts_page_size=RECENT_SHORTS_PAGE_SIZE,
        stripe_ready=stripe_is_configured(),
        stripe_publishable_key=STRIPE_PUBLISHABLE_KEY,
        search_query=search_query,
        coachmark_user_scope=f"user-{current_user['id']}",
        my_videos_status_url=url_for("video_shorts_bp.my_videos_processing_status"),
        my_videos_ingest_url=url_for("video_shorts_bp.quick_short_ingest_youtube"),
        my_videos_counts_url=url_for("video_shorts_bp.my_videos_short_counts"),
        generate_url_template=url_for("video_shorts_bp.generate_short", video_pk=0),
        retry_url_template=url_for("video_shorts_bp.retry_my_video_processing", video_pk=0),
        allow_video_management=True,
        allow_video_title_edit=True,
        delete_video_fallback_url=url_for("video_shorts_bp.my_videos_page"),
        hide_my_videos_coachmark=(
            load_user_bool_preference(
                current_user["id"], HIDE_MY_VIDEOS_COACHMARK_PREFERENCE_KEY, default=False
            )
            or _suppress_coachmark_for_magic_link_account(
                has_password=has_password,
                has_google_login=has_google_login,
                magic_link_session=bool(session.get("vs_magic_link_session")),
            )
        ),
    )
    context.update(extra_context or {})
    return render_template(template_name, **context)


@video_shorts_bp.route("/my-videos/processing-status", methods=["GET"])
def my_videos_processing_status():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(ok=False, message="Authentication required."), 401
    raw_ids = request.args.get("video_ids") or ""
    video_ids = []
    for raw_value in raw_ids.split(",")[:100]:
        try:
            video_ids.append(int(raw_value))
        except (TypeError, ValueError):
            continue
    statuses = get_video_ingestion_statuses(
        owner_user_id=str(current_user["id"]),
        brand_id=current_brand_id(),
        video_pks=video_ids,
    )
    return jsonify(ok=True, statuses=statuses)


@video_shorts_bp.route("/my-videos/<int:video_pk>/retry-processing", methods=["POST"])
def retry_my_video_processing(video_pk: int):
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(ok=False, message="Authentication required."), 401
    return retry_video_processing_for_user(
        video_pk=video_pk,
        user_id=str(current_user["id"]),
        brand_id=current_brand_id(),
    )


def retry_video_processing_for_user(*, video_pk, user_id, brand_id, job_payload_extra=None):
    conn = get_db_readonly()
    try:
        brand_clause = "v.brand_id = ?" if brand_id else "v.brand_id IS NULL"
        params = [video_pk, str(user_id)]
        if brand_id:
            params.append(str(brand_id))
        row = conn.execute(
            f"""
            SELECT v.video_id, v.title, v.thumbnail_url, v.duration_seconds,
                   v.video_url, v.transcript_status, COALESCE(c.channel_url, '')
            FROM youtube_videos v
            LEFT JOIN youtube_channels c ON c.channel_id = v.channel_id
            WHERE v.id = ?
              AND CAST(v.owner_user_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND {brand_clause}
              AND v.deleted_at IS NULL
            LIMIT 1
            """,
            params,
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify(ok=False, message="Video not found."), 404

    stale_conn = get_db_readonly()
    try:
        stale_brand_clause = (
            "coalesce(payload_json ->> 'brand_id', '') = ?" if brand_id
            else "coalesce(payload_json ->> 'brand_id', '') = ''"
        )
        stale_params = [str(user_id), str(video_pk)]
        if brand_id:
            stale_params.append(str(brand_id))
        stale_rows = stale_conn.execute(
            f"""
            SELECT id
            FROM shorts_render_jobs
            WHERE CAST(user_id AS VARCHAR) = CAST(? AS VARCHAR)
              AND payload_json ->> 'video_pk' = ?
              AND {stale_brand_clause}
              AND status IN ('queued', 'processing', 'running', 'claimed')
              AND created_at < CURRENT_TIMESTAMP - INTERVAL '{IMPORT_PROGRESS_MAX_AGE_HOURS} hours'
              AND coalesce(updated_at, created_at) < CURRENT_TIMESTAMP - INTERVAL '{IMPORT_STALE_AFTER_MINUTES} minutes'
              AND (
                    type IN ('normalize_upload', 'transcribe_upload', 'ingest_youtube', 'auto_suggest_render')
                    OR (
                        type = 'render_short'
                        AND (
                            lower(coalesce(payload_json ->> 'job_origin', '')) IN ('auto', 'auto_suggest')
                            OR lower(coalesce(payload_json ->> 'auto_suggest_default', '')) IN ('true', '1', 'yes')
                        )
                    )
                  )
            """,
            stale_params,
        ).fetchall()
    finally:
        stale_conn.close()
    for stale_row in stale_rows:
        cancel_job(str(stale_row[0]), "Superseded by an explicit retry after the import became stale.")

    status = get_video_ingestion_statuses(
        owner_user_id=str(user_id),
        brand_id=brand_id,
        video_pks=[video_pk],
    ).get(str(video_pk), {})
    if status.get("active"):
        return jsonify(ok=True, status=status, message="Processing is already running."), 202

    video_id = str(row[0] or "").strip()
    transcript_ready = str(row[5] or "").strip().lower() in {"done", "ready", "complete", "completed"}
    try:
        if transcript_ready:
            from app.video_shorts.routes import generation

            if status.get("auto_render_status") == "failed":
                try:
                    failed_plan_index = int(status.get("auto_render_plan_index"))
                except (TypeError, ValueError):
                    return jsonify(ok=False, message="We couldn't identify the failed first clip."), 409
                retry_result = generation._enqueue_auto_render_for_plan_entry(
                    owner_user_id=str(user_id),
                    brand_id=str(brand_id or ""),
                    video_pk=video_pk,
                    plan_index=failed_plan_index,
                    default_customer=True,
                )
                if not retry_result.get("ok"):
                    return jsonify(
                        ok=False,
                        message=retry_result.get("message") or "We couldn't retry the first clip right now.",
                    ), int(retry_result.get("status_code") or 409)
                return jsonify(
                    ok=True,
                    message="First clip restarted.",
                    status={
                        "stage": "creating_clip",
                        "active": True,
                        "failed": False,
                        "message": "Creating your first clip…",
                        "auto_render_status": "active",
                    },
                ), 202

            queued = generation.enqueue_auto_suggest_render_job_after_transcript(
                owner_user_id=str(user_id),
                brand_id=brand_id,
                video_pk=video_pk,
                video_id=video_id,
                ingest_source="user_local_upload" if str(row[6] or "") == "local://uploads" else "user_youtube_import",
            )
            if not queued:
                return jsonify(ok=False, message="There is no failed processing step to retry."), 409
        elif extract_video_id(str(row[4] or "")):
            from app.video_shorts.routes.quick_short import ingest_youtube_for_user

            ingest_youtube_for_user(
                user_id=str(user_id),
                brand_id=brand_id,
                video_url=str(row[4]),
                source="video_processing_retry",
                existing_video_pk=video_pk,
                existing_video_id=video_id,
                job_payload_extra=job_payload_extra,
            )
        elif str(row[6] or "") == "local://uploads" or video_id.startswith("local_"):
            from app.video_shorts.services.quick_short_flow import STATUS_INGESTING, create_session, update_session
            from app.video_shorts.services.render_jobs import JOB_TYPE_TRANSCRIBE_UPLOAD, enqueue_job
            from app.video_shorts.services.storage import storage_reference_key

            source_key = storage_reference_key(str(row[4] or ""))
            if not source_key:
                return jsonify(ok=False, message="The uploaded source file could not be found."), 409
            retry_session = create_session(
                user_id=str(user_id),
                brand_id=brand_id,
                source_type="upload",
                source_filename=str(row[1] or video_id),
                payload={"upload": {"video_id": video_id, "source_key": source_key}},
            )
            retry_payload = {
                "quick_session_id": str(retry_session["id"]),
                "video_pk": video_pk,
                "video_id": video_id,
                "source_key": source_key,
                "owner_user_id": str(user_id),
                "brand_id": brand_id,
                "duration_seconds": row[3],
                "ingest_source": "user_local_upload",
            }
            retry_payload.update(job_payload_extra or {})
            queued = enqueue_job(
                user_id=str(user_id),
                job_type=JOB_TYPE_TRANSCRIBE_UPLOAD,
                payload=retry_payload,
                input_hash=hashlib.sha256(
                    f"retry-upload:{user_id}:{brand_id}:{video_id}:{retry_session['id']}".encode("utf-8")
                ).hexdigest(),
            )
            update_session(
                str(retry_session["id"]),
                status=STATUS_INGESTING,
                video_pk=video_pk,
                video_id=video_id,
                ingest_job_id=(queued.get("job") or {}).get("id"),
                result={"stage": "transcribing", "message": "Preparing your transcript..."},
            )
        else:
            return jsonify(ok=False, message="The source video could not be found."), 409
    except Exception:
        current_app.logger.exception("Video processing retry failed video_pk=%s", video_pk)
        return jsonify(ok=False, message="We couldn't restart processing right now. Please try again."), 500
    return jsonify(ok=True, message="Processing restarted."), 202


@video_shorts_bp.route("/my-videos/<int:video_pk>/delete-summary", methods=["GET"])
def my_video_delete_summary(video_pk: int):
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(ok=False, message="Authentication required."), 401
    return video_delete_summary_response_for_user(
        video_pk=video_pk,
        owner_user_id=str(current_user["id"]),
        brand_id=current_brand_id(),
    )


def video_delete_summary_response_for_user(*, video_pk: int, owner_user_id: str, brand_id):
    try:
        summary = preview_video_deletion(
            video_pk=video_pk,
            owner_user_id=owner_user_id,
            brand_id=brand_id,
        )
        source_video_id = str(summary.pop("source_video_id", "") or "")
        if not summary.get("thumbnail_url") and source_video_id:
            summary["thumbnail_url"] = _cached_preview_frame_url(source_video_id)
        return jsonify(ok=True, summary=summary)
    except VideoDeletionNotFound:
        return jsonify(ok=False, message="Video not found."), 404


@video_shorts_bp.route("/my-videos/<int:video_pk>/delete", methods=["POST"])
def delete_my_video(video_pk: int):
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(ok=False, message="Authentication required."), 401
    return request_video_delete_response_for_user(
        video_pk=video_pk,
        owner_user_id=str(current_user["id"]),
        brand_id=current_brand_id(),
        deleted_by=str(current_user["id"]),
        redirect_url=url_for("video_shorts_bp.my_videos_page"),
    )


def request_video_delete_response_for_user(
    *, video_pk: int, owner_user_id: str, brand_id, deleted_by: str, redirect_url: str
):
    try:
        summary = request_video_deletion(
            video_pk=video_pk,
            owner_user_id=owner_user_id,
            brand_id=brand_id,
            deleted_by=deleted_by,
        )
        return jsonify(
            ok=True,
            message="Video deleted. Stored files are being removed in the background.",
            summary=summary,
            redirect_url=redirect_url,
        ), 202
    except VideoDeletionConflict as exc:
        return jsonify(ok=False, message=str(exc)), 409
    except VideoDeletionNotFound:
        return jsonify(ok=False, message="Video not found."), 404


@video_shorts_bp.route("/my-videos/recent-shorts", methods=["GET"])
def my_videos_recent_shorts():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    brand_id = current_brand_id()
    user_tz = current_user.get("time_zone") or DEFAULT_TIME_ZONE
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except Exception:
        offset = 0
    try:
        focus_video_pk = int(request.args.get("focus_video") or 0) or None
    except Exception:
        focus_video_pk = None
    conn = get_db_readonly()
    try:
        shorts, has_more = _load_recent_short_cards(
            conn,
            current_user["id"],
            brand_id,
            user_tz,
            limit=RECENT_SHORTS_PAGE_SIZE,
            offset=offset,
            focus_video_pk=focus_video_pk,
        )
    finally:
        conn.close()
    return jsonify(
        {
            "ok": True,
            "shorts": shorts,
            "has_more": has_more,
            "next_offset": offset + len(shorts),
        }
    )


@video_shorts_bp.route("/my-videos/short-counts", methods=["GET"])
def my_videos_short_counts():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    return video_short_counts_response_for_user(
        owner_user_id=str(current_user["id"]),
        brand_id=current_brand_id(),
    )


def video_short_counts_response_for_user(*, owner_user_id: str, brand_id):
    conn = get_db_readonly()
    try:
        counts = _short_counts_by_video(conn, owner_user_id, brand_id)
    finally:
        conn.close()
    return jsonify(
        {
            "ok": True,
            "counts": {
                str(video_pk): {"shorts": values[0], "published": values[1]}
                for video_pk, values in counts.items()
            },
        }
    )


@video_shorts_bp.route("/my-videos/preferences/coachmark", methods=["POST"])
def update_my_videos_coachmark_preference():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    payload = request.get_json(silent=True) or {}
    hide = bool(payload.get("hide"))
    save_user_bool_preference(current_user["id"], HIDE_MY_VIDEOS_COACHMARK_PREFERENCE_KEY, hide)
    return jsonify({"ok": True, "hide": hide})


@video_shorts_bp.route("/my-videos/<int:video_pk>/title", methods=["POST"])
def update_my_video_title(video_pk: int):
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"success": False, "message": "Authentication required."}), 401

    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title") or "").strip()
    if not title:
        return jsonify({"success": False, "message": "Title cannot be empty."}), 400
    title = title[:255]
    brand_id = current_brand_id()

    conn = get_db()
    try:
        if brand_id:
            row = conn.execute(
                """
                SELECT id
                FROM youtube_videos
                WHERE id = ?
                  AND owner_user_id = ?
                  AND brand_id = ?
                LIMIT 1
                """,
                [video_pk, current_user["id"], brand_id],
            ).fetchone()
            if not row:
                return jsonify({"success": False, "message": "Video not found."}), 404
            conn.execute(
                """
                UPDATE youtube_videos
                SET title = ?
                WHERE id = ?
                  AND owner_user_id = ?
                  AND brand_id = ?
                """,
                [title, video_pk, current_user["id"], brand_id],
            )
        else:
            row = conn.execute(
                """
                SELECT id
                FROM youtube_videos
                WHERE id = ?
                  AND owner_user_id = ?
                  AND brand_id IS NULL
                LIMIT 1
                """,
                [video_pk, current_user["id"]],
            ).fetchone()
            if not row:
                return jsonify({"success": False, "message": "Video not found."}), 404
            conn.execute(
                """
                UPDATE youtube_videos
                SET title = ?
                WHERE id = ?
                  AND owner_user_id = ?
                  AND brand_id IS NULL
                """,
                [title, video_pk, current_user["id"]],
            )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"success": True, "title": title})


@video_shorts_bp.route("/channels", methods=["GET", "POST"])
def channels_page():
    current_user = getattr(g, "vs_current_user", None)
    if current_user and not _is_sources_owner(current_user):
        return redirect(url_for("video_shorts_bp.my_videos_page"))
    brand_id = current_brand_id()
    preferred_channel_ids = _preferred_brand_channel_ids(
        (current_user or {}).get("id"),
        brand_id,
    )
    user_tz = (current_user or {}).get("time_zone") or DEFAULT_TIME_ZONE
    schema_conn = get_db()
    ensure_brand_schema(schema_conn)
    ensure_channel_owner_schema(schema_conn)
    _ensure_video_crop_schema(schema_conn)
    if current_user:
        music_channel_row = schema_conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [current_user["id"], MUSIC_CHANNEL_NAME, brand_id],
        ).fetchone()
        if not music_channel_row:
            has_music_only = schema_conn.execute(
                """
                SELECT 1
                FROM youtube_videos
                WHERE owner_user_id = ?
                  AND COALESCE(is_music_only, false) = true
                LIMIT 1
                """,
                [current_user["id"]],
            ).fetchone()
            if has_music_only:
                schema_conn.execute(
                    """
                    INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, is_active, brand_id)
                    VALUES (?, ?, ?, ?, ?, true, ?)
                    """,
                    [
                        _pseudo_channel_id("music", current_user["id"], brand_id),
                        MUSIC_CHANNEL_NAME,
                        "local://music-uploads",
                        "Music-only local uploads",
                        current_user["id"],
                        brand_id,
                    ],
                )
                music_channel_row = schema_conn.execute(
                    """
                    SELECT channel_id
                    FROM youtube_channels
                    WHERE owner_user_id = ?
                      AND channel_name = ?
                      AND brand_id = ?
                    """,
                    [current_user["id"], MUSIC_CHANNEL_NAME, brand_id],
                ).fetchone()
        if music_channel_row:
            schema_conn.execute(
                """
                UPDATE youtube_videos
                SET channel_id = ?
                WHERE owner_user_id = ?
                  AND COALESCE(is_music_only, false) = true
                  AND (channel_id IS NULL OR CAST(channel_id AS VARCHAR) <> CAST(? AS VARCHAR))
                """,
                [music_channel_row[0], current_user["id"], music_channel_row[0]],
            )
        podcast_channel_row = schema_conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id = ?
              AND channel_name = ?
              AND brand_id = ?
            """,
            [current_user["id"], PODCAST_CHANNEL_NAME, brand_id],
        ).fetchone()
        if not podcast_channel_row:
            has_podcast = schema_conn.execute(
                """
                SELECT 1
                FROM youtube_videos
                WHERE owner_user_id = ?
                  AND COALESCE(podcast_audio_filename, '') <> ''
                LIMIT 1
                """,
                [current_user["id"]],
            ).fetchone()
            if has_podcast:
                schema_conn.execute(
                    """
                    INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, is_active, brand_id)
                    VALUES (?, ?, ?, ?, ?, true, ?)
                    """,
                    [
                        _pseudo_channel_id("podcast", current_user["id"], brand_id),
                        PODCAST_CHANNEL_NAME,
                        "local://podcast-uploads",
                        "Podcast local uploads",
                        current_user["id"],
                        brand_id,
                    ],
                )
                podcast_channel_row = schema_conn.execute(
                    """
                    SELECT channel_id
                    FROM youtube_channels
                    WHERE owner_user_id = ?
                      AND channel_name = ?
                      AND brand_id = ?
                    """,
                    [current_user["id"], PODCAST_CHANNEL_NAME, brand_id],
                ).fetchone()
        if podcast_channel_row:
            schema_conn.execute(
                """
                UPDATE youtube_videos
                SET channel_id = ?
                WHERE owner_user_id = ?
                  AND COALESCE(podcast_audio_filename, '') <> ''
                  AND (channel_id IS NULL OR CAST(channel_id AS VARCHAR) <> CAST(? AS VARCHAR))
                """,
                [podcast_channel_row[0], current_user["id"], podcast_channel_row[0]],
            )
    schema_conn.close()

    # ----- POST: add channel -----
    if request.method == "POST":
        channel_name = (request.form.get("channel_name") or "").strip()
        channel_url = (request.form.get("channel_url") or "").strip()
        notes = (request.form.get("notes") or "").strip() or None

        if not channel_name or not channel_url:
            flash("Channel name and URL are required.", "danger")
            return redirect(url_for("video_shorts_bp.channels_page"))

        conn = get_db()
        owner_id = current_user["id"] if current_user else None
        resolved_owner_id, resolved_brand_id = resolve_stored_token_owner_brand(owner_id, brand_id)
        existing = conn.execute(
            """
            SELECT channel_id
            FROM youtube_channels
            WHERE owner_user_id IS NOT DISTINCT FROM ?
              AND brand_id IS NOT DISTINCT FROM ?
              AND (
                lower(channel_url) = lower(?)
                OR lower(channel_name) = lower(?)
              )
            LIMIT 1
            """,
            [resolved_owner_id, resolved_brand_id, channel_url, channel_name],
        ).fetchone()
        if existing:
            conn.close()
            flash("This channel already exists.", "warning")
            return redirect(url_for("video_shorts_bp.channels_page"))

        next_channel_id = _next_channel_id(conn)
        conn.execute(
            """
            INSERT INTO youtube_channels (channel_id, channel_name, channel_url, notes, owner_user_id, brand_id, is_active)
            VALUES (?, ?, ?, ?, ?, ?, true)
            """,
            [next_channel_id, channel_name, channel_url, notes, resolved_owner_id, resolved_brand_id],
        )
        conn.commit()
        conn.close()

        flash("Channel added successfully!", "success")
        return redirect(url_for("video_shorts_bp.channels_page"))

    # ----- GET: list channels with progress -----
    conn = get_db_readonly()

    params = []
    where_clause = ""
    if current_user:
        where_clause = "WHERE c.owner_user_id = ?"
        params.append(current_user["id"])
        if brand_id:
            where_clause += " AND c.brand_id = ?"
            params.append(brand_id)
        else:
            where_clause += " AND c.brand_id IS NULL"
    import_exclusion_sql = """
        lower(trim(coalesce(c.notes, ''))) NOT IN (
            'add by url import',
            'quick short import'
        )
    """
    where_clause += (
        f" AND {import_exclusion_sql}"
        if where_clause
        else f"WHERE {import_exclusion_sql}"
    )
    if "channel_id" in table_columns(conn, "autopilot_leads"):
        outreach_exclusion_sql = """
            lower(trim(coalesce(c.notes, ''))) <> 'autopilot lead import'
            AND NOT EXISTS (
                    SELECT 1
                    FROM autopilot_leads outreach_lead
                    WHERE CAST(outreach_lead.channel_id AS VARCHAR) = CAST(c.channel_id AS VARCHAR)
            )
        """
        where_clause += (
            f" AND {outreach_exclusion_sql}"
            if where_clause
            else f"WHERE {outreach_exclusion_sql}"
        )
    rows = conn.execute(
        f"""
        SELECT
            c.channel_id,
            c.channel_name,
            c.channel_url,
            c.added_at,
            c.youtube_channel_id,
            c.uploads_playlist_id,
            c.total_videos,
            c.is_active,
            c.next_page_token,
            c.owner_user_id,
            COALESCE(v.pulled_videos, 0) AS pulled_videos,
            COALESCE(p.pending_videos, 0) AS pending_videos,
            COALESCE(p.downloaded_videos, 0) AS downloaded_videos
        FROM youtube_channels c
        LEFT JOIN (
            SELECT channel_id, COUNT(*) AS pulled_videos
            FROM youtube_videos
            WHERE deleted_at IS NULL
            GROUP BY channel_id
        ) v
          ON v.channel_id = c.channel_id
        LEFT JOIN (
            SELECT channel_id,
                   COUNT(*) FILTER (WHERE lower(coalesce(download_status,'')) = 'pending') AS pending_videos,
                   COUNT(*) FILTER (WHERE lower(coalesce(download_status,'')) = 'downloaded') AS downloaded_videos
            FROM youtube_videos
            WHERE deleted_at IS NULL
            GROUP BY channel_id
        ) p
          ON p.channel_id = c.channel_id
        {where_clause}
        ORDER BY c.channel_id DESC
        """
        ,
        params,
    ).fetchall()

    cols = [d[0] for d in conn.description]
    channels = [dict(zip(cols, r)) for r in rows]
    conn.close()
    if preferred_channel_ids:
        channels = [
            channel
            for channel in channels
            if str(channel.get("channel_id")) in preferred_channel_ids
        ]

    # progress hesapla
    for ch in channels:
        if ch.get("is_pseudo"):
            continue
        pulled = ch.get("pulled_videos") or 0
        total = ch.get("total_videos")
        if total and total > 0:
            completion_pct = int(pulled * 100 / total)
            downloaded = min(ch.get("downloaded_videos") or 0, total)
            download_pct = int(downloaded * 100 / total)
            ch["completion_pct"] = completion_pct
            ch["download_pct"] = min(completion_pct, download_pct)
        else:
            ch["completion_pct"] = None
            ch["download_pct"] = 0
        ch["added_at_display"] = _format_channel_timestamp(ch.get("added_at"), user_tz)

    real_source_count = sum(
        1 for ch in channels if not str(ch.get("channel_url") or "").startswith("local://")
    )

    return render_template(
        "channels.html",
        channels=channels,
        real_source_count=real_source_count,
    )


@video_shorts_bp.route("/channels/<int:channel_id>/set_active", methods=["POST"])
def set_channel_active(channel_id):
    current_user = getattr(g, "vs_current_user", None)
    if not _is_sources_owner(current_user):
        return redirect(url_for("video_shorts_bp.my_videos_page"))
    brand_id = current_brand_id()

    is_active_str = request.form.get("is_active", "0")
    is_active = 1 if is_active_str == "1" else 0

    conn = get_db()
    ensure_channel_owner_schema(conn)
    owner_row = conn.execute(
        """
        SELECT owner_user_id
        FROM youtube_channels
        WHERE channel_id = ?
          AND owner_user_id = ?
          AND ((? IS NULL AND brand_id IS NULL) OR brand_id = ?)
        """,
        [channel_id, current_user["id"] if current_user else None, brand_id, brand_id],
    ).fetchone()
    owner_id = owner_row[0] if owner_row else None
    if not current_user or owner_id != current_user["id"]:
        conn.close()
        flash("You do not have permission to update this channel.", "danger")
        return redirect(url_for("video_shorts_bp.channels_page"))
    conn.execute(
        """
        UPDATE youtube_channels
        SET is_active = ?
        WHERE channel_id = ?
          AND owner_user_id = ?
          AND ((? IS NULL AND brand_id IS NULL) OR brand_id = ?)
        """,
        [is_active, channel_id, current_user["id"], brand_id, brand_id],
    )
    conn.close()

    if is_active:
        flash("Channel marked as active.", "success")
    else:
        flash("Channel marked as inactive.", "secondary")

    return redirect(url_for("video_shorts_bp.channels_page"))


@video_shorts_bp.route("/channels/delete/<int:channel_id>", methods=["POST"])
def delete_channel(channel_id):
    current_user = getattr(g, "vs_current_user", None)
    if not _is_sources_owner(current_user):
        return redirect(url_for("video_shorts_bp.my_videos_page"))
    conn = get_db()
    ensure_channel_owner_schema(conn)
    brand_id = current_brand_id()
    if brand_id:
        owner_row = conn.execute(
            """
            SELECT owner_user_id
            FROM youtube_channels
            WHERE channel_id = ?
              AND owner_user_id = ?
              AND brand_id = ?
            """,
            [channel_id, current_user["id"] if current_user else None, brand_id],
        ).fetchone()
    else:
        owner_row = conn.execute(
            """
            SELECT owner_user_id
            FROM youtube_channels
            WHERE channel_id = ?
              AND owner_user_id = ?
              AND brand_id IS NULL
            """,
            [channel_id, current_user["id"] if current_user else None],
        ).fetchone()
    owner_id = owner_row[0] if owner_row else None
    if not current_user or owner_id != current_user["id"]:
        conn.close()
        flash("You do not have permission to delete this channel.", "danger")
        return redirect(url_for("video_shorts_bp.channels_page"))
    try:
        if brand_id:
            video_rows = conn.execute(
                """
                SELECT video_id, id
                FROM youtube_videos
                WHERE channel_id = ?
                  AND owner_user_id = ?
                  AND brand_id = ?
                """,
                [channel_id, current_user["id"], brand_id],
            ).fetchall()
        else:
            video_rows = conn.execute(
                """
                SELECT video_id, id
                FROM youtube_videos
                WHERE channel_id = ?
                  AND owner_user_id = ?
                  AND brand_id IS NULL
                """,
                [channel_id, current_user["id"]],
            ).fetchall()
        video_ids = [str(row[0] or "").strip() for row in video_rows if str(row[0] or "").strip()]
        video_pks = [row[1] for row in video_rows]
        tenant_media.lock_source_references(conn)
        unshared_video_ids = [vid for vid in video_ids if not tenant_media.other_source_references(conn, vid, excluding_pks=video_pks)]

        clip_filenames: set[str] = set()
        if video_ids:
            placeholders = ", ".join("?" for _ in video_ids)
            if brand_id:
                generated_rows = conn.execute(
                    f"""
                    SELECT clip_filename, output_filename
                    FROM shorts_generated_videos
                    WHERE source_video_id IN ({placeholders})
                      AND brand_id = ? AND user_id = ?
                    """,
                    [*video_ids, brand_id, current_user["id"]],
                ).fetchall()
            else:
                generated_rows = conn.execute(
                    f"""
                    SELECT clip_filename, output_filename
                    FROM shorts_generated_videos
                    WHERE source_video_id IN ({placeholders})
                      AND brand_id IS NULL AND user_id = ?
                    """,
                    [*video_ids, current_user["id"]],
                ).fetchall()
            for row in generated_rows:
                for value in row:
                    safe_name = Path(str(value or "")).name
                    if safe_name:
                        clip_filenames.add(safe_name)

        for clip_filename in clip_filenames:
            _delete_short_media(clip_filename, owner_user_id=current_user["id"], brand_id=brand_id)

        for video_id in video_ids:
            _delete_source_video_media(video_id, conn=conn, excluding_pks=video_pks)

        if video_ids:
            try:
                clear_done_job_cache_for_videos(
                    user_id=str(current_user["id"] or ""),
                    source_video_ids=video_ids,
                )
            except Exception as exc:
                current_app.logger.warning("Failed to clear render cache for deleted channel videos: %s", exc)

        if clip_filenames:
            clip_placeholders = ", ".join("?" for _ in clip_filenames)
            conn.execute(
                f"DELETE FROM shorts_storage_assets WHERE file_key IN ({clip_placeholders})",
                [*(tenant_media.asset_key(name) for name in clip_filenames)],
            )
        source_asset_keys = []
        for video_id in unshared_video_ids:
            for suffix in SOURCE_VIDEO_SUFFIXES:
                source_asset_keys.append(f"downloaded:{video_id}{suffix}")
        if source_asset_keys:
            source_asset_placeholders = ", ".join("?" for _ in source_asset_keys)
            conn.execute(
                f"DELETE FROM shorts_storage_assets WHERE file_key IN ({source_asset_placeholders})",
                source_asset_keys,
            )

        if video_ids:
            transcript_placeholders = ", ".join("?" for _ in video_ids)
            for unshared_video_id in unshared_video_ids:
                conn.execute("DELETE FROM youtube_transcripts WHERE video_id = ?", [unshared_video_id])
            if brand_id:
                conn.execute(
                    f"""
                    DELETE FROM shorts_generated_videos
                    WHERE source_video_id IN ({transcript_placeholders})
                      AND brand_id = ? AND user_id = ?
                    """,
                    [*video_ids, brand_id, current_user["id"]],
                )
                conn.execute(
                    """
                    DELETE FROM youtube_videos
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id = ?
                    """,
                    [channel_id, current_user["id"], brand_id],
                )
                conn.execute(
                    """
                    DELETE FROM youtube_channels
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id = ?
                    """,
                    [channel_id, current_user["id"], brand_id],
                )
            else:
                conn.execute(
                    f"""
                    DELETE FROM shorts_generated_videos
                    WHERE source_video_id IN ({transcript_placeholders})
                      AND brand_id IS NULL AND user_id = ?
                    """,
                    [*video_ids, current_user["id"]],
                )
                conn.execute(
                    """
                    DELETE FROM youtube_videos
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id IS NULL
                    """,
                    [channel_id, current_user["id"]],
                )
                conn.execute(
                    """
                    DELETE FROM youtube_channels
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id IS NULL
                    """,
                    [channel_id, current_user["id"]],
                )
        else:
            if brand_id:
                conn.execute(
                    """
                    DELETE FROM youtube_channels
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id = ?
                    """,
                    [channel_id, current_user["id"], brand_id],
                )
            else:
                conn.execute(
                    """
                    DELETE FROM youtube_channels
                    WHERE channel_id = ?
                      AND owner_user_id = ?
                      AND brand_id IS NULL
                    """,
                    [channel_id, current_user["id"]],
                )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        current_app.logger.exception("Failed to delete channel %s for user=%s brand=%s", channel_id, current_user["id"], brand_id)
        conn.close()
        flash("Channel could not be deleted.", "danger")
        return redirect(url_for("video_shorts_bp.channels_page"))
    conn.close()

    flash("Channel deleted.", "warning")
    return redirect(url_for("video_shorts_bp.channels_page"))
