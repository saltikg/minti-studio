import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from flask import current_app, flash, g, has_app_context, jsonify, redirect, request, url_for

from app.video_shorts import video_shorts_bp
from app.video_shorts.config import (
    CAPTION_API_TOKEN,
    DISCOVERY_SEARCH_RECENCY_DAYS,
    DISCOVERY_SEARCH_VIDEO_DURATIONS,
    FACE_CHECK_ENFORCE,
    OPENAI_MODEL,
    OUTREACH_MAX_SUBS,
    _openai_client,
)
from app.video_shorts.services.auth_protection import RateLimitRule, check_rate_limits
from app.video_shorts.services.brands import current_brand_id, ensure_brand_schema
from app.video_shorts.services.db import (
    _ensure_transcript_schema,
    _ensure_video_crop_schema,
    ensure_channel_owner_schema,
    ensure_postgres_youtube_transcripts_id_default,
    ensure_youtube_video_local_bucket_schema,
    get_db,
    get_db_readonly,
    table_columns,
)
from app.video_shorts.services.error_capture import CLIENT_ERROR_MAX_BODY_BYTES, capture_client_error, current_event_user_id
from app.video_shorts.services.email_verification import send_autopilot_upgrade_request_email
from app.video_shorts.services.render_jobs import DISCOVERY_JOB_ORIGIN, JOB_TYPE_ENRICH_DISCOVERY_EMAILS, enqueue_preview_frame_job, enqueue_worker_job, get_job
from app.video_shorts.services.discovery_promote_queue import (
    enqueue_discovery_promote_request,
    ensure_discovery_promote_queue_schema,
    load_promote_status_payload,
    promote_queue_count,
    store_outreach_first_name_if_needed,
)
from app.video_shorts.services.discovery_face_check import check_face_on_camera
from app.video_shorts.services.niche_admin_seeds import classify_niche_focus
from app.video_shorts.services.niche_definitions import load_niche_definition
from app.video_shorts.services.discovery_blocklist import (
    discovery_lead_blocked_sql,
    discovery_blocklist_prompt_text,
    discovery_text_is_blocked,
    refresh_discovery_lead_categories,
)
from app.video_shorts.services.discovery_keyword_metrics import ensure_discovery_keyword_unique_results
from app.video_shorts.services.discovery_email_priority import mark_blocked_enrichment
from app.video_shorts.services.discovery_canonical_categories import (
    CONTENT_CATEGORY_MODEL,
    classify_discovery_channel_categories,
    effective_category_sql,
    ensure_content_category_schema,
    load_active_content_categories,
)
from app.video_shorts.services.outreach_category_policy import category_is_blocked, load_blocked_outreach_categories
from app.video_shorts.services.outreach_email_templates import normalize_s1_template
from app.video_shorts.services.transcript_service import _normalize_segments_for_use
from app.video_shorts.services.user_events import prepare_transcript_completed_transition, track_event
from app.video_shorts.services.usage_metering import add_transcription_minutes, get_usage_snapshot
from app.video_shorts.services.autopilot_leads import (
    AutopilotLeadSchemaUnavailable,
    create_autopilot_lead_from_video,
)
from app.video_shorts.services.apify_enrich import apify_trakk_enrich
from app.video_shorts.youtube_api import (
    YoutubeApiError,
    _parse_duration_iso8601,
    _youtube_get_json,
    extract_channel_id,
    extract_video_id,
    fetch_channel_metadata_batch,
    fetch_channel_subscriber_counts,
    fetch_playlist_items_batch,
    fetch_video_metadata,
    get_channel_metadata,
)
from app.video_shorts.routes.videos import _get_or_create_real_youtube_channel, _load_admin_global_outreach_match


logger = logging.getLogger(__name__)

MENOPAUSE_DISCOVERY_CATEGORY = "Women's Hormones & Midlife Health"
MENOPAUSE_NICHE_SLUG = "menopause_hormones"
MENOPAUSE_PRIMARY_FOCUS = "hormones_midlife_health"


CLIENT_ERROR_RATE_LIMITS = [
    RateLimitRule(limit=10, window_seconds=60),
    RateLimitRule(limit=30, window_seconds=3600),
]
LONGFORM_WINDOW_DAYS = 60
SHORTS_WINDOW_DAYS = 15
UPLOAD_SAMPLE_SIZE = 50
SOURCE_VIDEO_LOOKBACK_LIMIT = 30
SOURCE_VIDEO_RANKING_LIMIT = 5
SOURCE_VIDEO_PICKER_LIMIT = 15
SOURCE_VIDEO_MIN_SECONDS = 5 * 60
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
CONTACT_LINE_RE = re.compile(r"(iletisim|iletişim|contact|business)", re.IGNORECASE)
LEAD_DISCOVERY_DEFAULT_MIN_SUBSCRIBERS = 1_000
LEAD_DISCOVERY_DEFAULT_MAX_SUBSCRIBERS = OUTREACH_MAX_SUBS
LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_60D = 2
LEAD_DISCOVERY_DEFAULT_MAX_SHORTS_15D = 3
LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_SECONDS = 300
LEAD_DISCOVERY_DEFAULT_SHORT_MAX_SECONDS = 180
LEAD_DISCOVERY_HARD_MIN_SUBSCRIBERS = 1_000
LEAD_DISCOVERY_HARD_MAX_SUBSCRIBERS = OUTREACH_MAX_SUBS
LEAD_DISCOVERY_HARD_MIN_LONGFORM_60D = 2
LEAD_DISCOVERY_MAX_KEYWORDS = 10
LEAD_DISCOVERY_MAX_RESULTS_PER_KEYWORD = 50
LEAD_DISCOVERY_MAX_CHANNELS_ENRICHED = 150
LEAD_DISCOVERY_EMAIL_VIDEO_DESCRIPTION_LIMIT = 5
LEAD_DISCOVERY_SEED_CHANNEL_LIMIT = 50
LEAD_DISCOVERY_SEED_RECENT_TITLES = 5
LEAD_DISCOVERY_EMAIL_ENRICH_LIMIT = 100
LEAD_DISCOVERY_QUEUE_TAKE_DEFAULT = 10
LEAD_DISCOVERY_QUEUE_TAKE_MAX = 20
SYNTHETIC_SEED_PREFIX = "[Synthetic discovery seed - no transcript]"
DISCOVERY_STARTING_CATEGORIES = [
    "Finance/retirement",
    "Career",
    "Relationships/family",
    "Business/marketing/digital products",
    "Personal development",
    "Faith/spirituality",
    "Parenting/education",
    "Health & wellness coaching",
]
DISCOVERY_CATEGORY_ACTIVE_STATUSES = {"active", "testing", "kept"}
DISCOVERY_CATEGORY_BLOCKED_STATUSES = {"dropped", "saturated", "excluded"}
DISCOVERY_KEYWORD_LANE_TARGETS = {
    "seed": 0,
    "icp_exploration": 5,
    "category_deepening": 15,
}
DISCOVERY_MANUAL_DAILY_TARGET = 20
DISCOVERY_LLM_DAILY_TARGET = 20
DISCOVERY_DAILY_CATEGORY_CAP = 3
DISCOVERY_KEYWORD_MIN_WORDS = 2
DISCOVERY_KEYWORD_MAX_WORDS = 6
DISCOVERY_PROMOTION_OWNER_USER_ID = "f97df4cb-93de-4761-9c39-62d303261b0a"
DISCOVERY_PROMOTION_BRAND_ID = "63f772f8-2d31-4416-9239-c546949bfa98"
DISCOVERY_DEEPENING_PRIORITY_GROUPS = [
    ["Women's Hormones & Midlife Health", "Menopause & perimenopause", "PCOS & women's hormones"],
    ["Pain management"],
    ["Dental & oral health"],
    ["Physical therapy & back/neck pain"],
    ["Psychiatry & mental health"],
    ["Cardiology & heart health", "Blood pressure & cholesterol"],
    ["Endocrinology, diabetes & thyroid", "Obesity medicine & GLP-1", "Endocrinology"],
    ["Gastroenterology & gut health"],
    ["Sleep medicine", "Urology & men's health", "Sports medicine", "Orthopedics & bone/joint injuries", "Dermatology & skin"],
]
MEDICAL_DISCOVERY_SPECIALTIES = [
    "OB/GYN & pregnancy", "Menopause & perimenopause", "Fertility", "PCOS & women's hormones",
    "Orthopedics & bone/joint injuries", "Sports medicine", "Physical therapy & back/neck pain",
    "Cardiology & heart health", "Blood pressure & cholesterol", "Endocrinology, diabetes & thyroid",
    "Obesity medicine & GLP-1", "Gastroenterology & gut health", "Liver health", "Kidney health",
    "Dermatology & skin", "Neurology, migraine & brain health", "Psychiatry & mental health",
    "Sleep medicine", "Pediatrics (for parents)", "Urology & men's health",
    "Rheumatology & autoimmune", "Lung health & asthma", "Allergy & immunology", "Eye health",
    "Dental & oral health", "ENT, hearing & sinus", "Pain management", "Geriatrics & longevity",
    "Clinical nutrition (dietitians)", "Cancer prevention & survivorship",
]
MEDICAL_DISCOVERY_OFF_FOCUS_TERMS = (
    "beekeeping", "pollinator", "gardening", "garden", "farming", "aquaponics", "composting",
    "plant", "herbalism", "foraging", "cooking", "culinary", "baking", "bread", "fermentation",
    "brewing", "mixology", "food", "woodworking", "diy", "craft", "crafting", "leather",
    "pottery", "ceramics", "textile", "fiber", "weaving", "dyeing", "sewing", "calligraphy",
    "dollhouse", "miniature", "toy making", "candle", "soap", "antique", "vintage",
    "reenactment", "instrument making", "aquascaping", "aquarium", "birdwatching", "astronomy",
    "stargazing", "ai tools",
)
CLINICAL_CREDENTIAL_TOKEN = r"(?:MD|M\.D\.|DO|D\.O\.|DPT|PT|RD|RDN|NP|PA-C|RN|DNP|LCSW|PsyD|PharmD)"
CLINICAL_DR_TITLE_RE = re.compile(r"(?<![A-Za-z0-9])(?P<token>Dr\.?)\s+(?=[A-Z][A-Za-z'’.-]+(?:\s|$))")
CLINICAL_COMMA_CREDENTIAL_RE = re.compile(
    rf",\s*(?P<token>{CLINICAL_CREDENTIAL_TOKEN})(?![A-Za-z0-9])"
)
CLINICAL_NAME_CREDENTIAL_RE = re.compile(
    rf"\b[A-Z][A-Za-z'’.-]+(?:\s+[A-Z][A-Za-z'’.-]+){{1,3}}\s+(?P<token>{CLINICAL_CREDENTIAL_TOKEN})(?![A-Za-z0-9])"
)
CLINICAL_ROLE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<token>Nurse|Dietitian|Nutritionist|Physician|Surgeon|Pediatrician|Pharmacist|Physiotherapist|Chiropractor|Midwife)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _duration_minutes(duration_seconds) -> float:
    try:
        seconds = float(duration_seconds or 0)
    except Exception:
        seconds = 0.0
    if seconds <= 0:
        return 0.0
    return round(seconds / 60.0, 2)


def _check_caption_token(req):
    token = req.headers.get("X-Api-Token")
    return bool(token and token == CAPTION_API_TOKEN)


def _parse_yt_timestamp(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _resolve_channel_context(raw_url: str):
    candidate = str(raw_url or "").strip()
    if not candidate:
        return None, None, ("missing_url", "Missing url.")

    video_id = extract_video_id(candidate)
    if video_id:
        meta = fetch_video_metadata(video_id)
        channel_id = str(meta.get("channel_id") or "").strip()
        if not channel_id:
            return None, None, ("channel_not_found", "Channel could not be resolved from video metadata.")
        return channel_id, meta, None

    channel_id = extract_channel_id(candidate)
    if not channel_id:
        return None, None, ("invalid_url", "Unsupported or invalid YouTube URL.")
    return str(channel_id).strip(), None, None


def _collect_recent_uploads(
    uploads_playlist_id: str,
    *,
    limit: int = UPLOAD_SAMPLE_SIZE,
    quota_counter: Optional[Dict[str, int]] = None,
    quota_feature: str = "discovery_enrichment",
):
    videos = []
    page_token = None
    while len(videos) < limit:
        if quota_counter is not None:
            quota_counter["enrichment_read_calls"] = int(quota_counter.get("enrichment_read_calls") or 0) + 1
            _increment_enrichment_method_counter(quota_counter, "playlistItems.list")
        batch = fetch_playlist_items_batch(
            playlist_id=uploads_playlist_id,
            page_token=page_token,
            max_results=min(50, limit),
            quota_feature=quota_feature,
        )
        batch_videos = batch.get("videos") or []
        if not batch_videos:
            break
        videos.extend(batch_videos)
        page_token = batch.get("next_page_token")
        if not page_token:
            break
    return videos[:limit]


def _subscriber_gate(subscriber_count):
    try:
        count = int(subscriber_count)
    except (TypeError, ValueError):
        return "hedef_disi"
    if LEAD_DISCOVERY_HARD_MIN_SUBSCRIBERS <= count <= OUTREACH_MAX_SUBS:
        return "uygun"
    return "hedef_disi"


def _hard_numeric_disqualification_reason(row: Dict[str, Any]) -> Optional[str]:
    reasons: List[str] = []
    try:
        subscriber_count = int(row.get("subscriber_count"))
    except (TypeError, ValueError):
        subscriber_count = None
    try:
        longform_count = int(row.get("longform_last_60d") or 0)
    except (TypeError, ValueError):
        longform_count = 0
    try:
        shorts_count = int(row.get("shorts_last_15d") or 0)
    except (TypeError, ValueError):
        shorts_count = 0
    row["already_posting_shorts"] = shorts_count > 8

    if subscriber_count is None:
        reasons.append("subscriber_count missing")
    elif subscriber_count < LEAD_DISCOVERY_HARD_MIN_SUBSCRIBERS:
        reasons.append(f"subscriber_count {subscriber_count} < {LEAD_DISCOVERY_HARD_MIN_SUBSCRIBERS}")
    elif subscriber_count > LEAD_DISCOVERY_HARD_MAX_SUBSCRIBERS:
        reasons.append(f"subscriber_count {subscriber_count} > {LEAD_DISCOVERY_HARD_MAX_SUBSCRIBERS}")
    if longform_count < LEAD_DISCOVERY_HARD_MIN_LONGFORM_60D:
        reasons.append(f"longform_last_60d {longform_count} < {LEAD_DISCOVERY_HARD_MIN_LONGFORM_60D}")
    if not reasons:
        return None
    return "Hard numeric gate failed: " + "; ".join(reasons)


def _clinical_credential_match(*values: Any) -> Optional[Dict[str, str]]:
    for value in values:
        text = str(value or "")
        for pattern in (CLINICAL_DR_TITLE_RE, CLINICAL_COMMA_CREDENTIAL_RE, CLINICAL_NAME_CREDENTIAL_RE, CLINICAL_ROLE_RE):
            match = pattern.search(text)
            if match:
                start = max(0, match.start() - 50)
                end = min(len(text), match.end() + 50)
                return {
                    "token": str(match.group("token")),
                    "context": text[start:end].replace("\n", " ").strip(),
                }
    return None


def _has_clinical_credential(*values: Any) -> bool:
    return _clinical_credential_match(*values) is not None


def _youtube_env_error_message(exc: Exception) -> str | None:
    message = str(exc or "").strip()
    lowered = message.lower()
    if "youtub" in lowered and ("api key" in lowered or "oauth" in lowered):
        return "YouTube API credentials are not configured for this environment."
    return None


def _resolve_brand_local_uploads_channel(conn, brand_id: str):
    row = conn.execute(
        """
        SELECT b.owner_user_id, c.channel_id, c.owner_user_id, c.brand_id
        FROM shorts_brands b
        LEFT JOIN youtube_channels c
          ON c.brand_id = b.id
         AND c.owner_user_id = b.owner_user_id
         AND lower(COALESCE(c.channel_url, '')) = 'local://uploads'
         AND COALESCE(c.is_active, true) = true
        WHERE b.id = ?
        LIMIT 1
        """,
        [brand_id],
    ).fetchone()
    if not row:
        return None
    owner_user_id = str(row[0] or "").strip() or None
    local_channel_id = row[1]
    local_owner_user_id = str(row[2] or "").strip() or None
    local_brand_id = str(row[3] or "").strip() or None
    if not owner_user_id or local_channel_id is None:
        return None
    if local_owner_user_id != owner_user_id or local_brand_id != brand_id:
        return None
    return {
        "owner_user_id": owner_user_id,
        "channel_id": local_channel_id,
        "brand_id": brand_id,
    }


def _video_already_in_bucket(conn, video_id: str, local_bucket_channel_id) -> bool:
    if not video_id or local_bucket_channel_id is None:
        return False
    row = conn.execute(
        """
        SELECT id
        FROM youtube_videos
        WHERE video_id = ?
          AND deleted_at IS NULL
          AND (channel_id = ? OR local_bucket_channel_id = ?)
        LIMIT 1
        """,
        [video_id, local_bucket_channel_id, local_bucket_channel_id],
    ).fetchone()
    return bool(row)


def _count_videos_for_creator_channel(conn, channel_id: str) -> int:
    normalized_channel_id = str(channel_id or "").strip()
    if not normalized_channel_id:
        return 0
    row = conn.execute(
        """
        SELECT COUNT(*)
        FROM youtube_videos v
        JOIN youtube_channels c
          ON c.channel_id = v.channel_id
        WHERE COALESCE(c.youtube_channel_id, '') = ?
          AND v.deleted_at IS NULL
        """,
        [normalized_channel_id],
    ).fetchone()
    try:
        return int((row or [0])[0] or 0)
    except Exception:
        return 0


def _extract_creator_email(description: str | None) -> str | None:
    match = EMAIL_RE.search(str(description or ""))
    if not match:
        return None
    return match.group(0).strip() or None


def _looks_like_urlish_name(value: str) -> bool:
    candidate = str(value or "").strip().lower()
    if not candidate:
        return False
    blocked_fragments = ("http", "www.", ".com", ".net", ".org", "/", "@")
    if any(fragment in candidate for fragment in blocked_fragments):
        return True
    return "." in candidate and "/" in candidate


def _extract_creator_name(description: str | None, channel_title: str | None) -> str | None:
    for raw_line in str(description or "").splitlines():
        line = raw_line.strip()
        if not line or not CONTACT_LINE_RE.search(line):
            continue
        if ":" not in line:
            continue
        candidate = line.split(":", 1)[1].strip()
        candidate = EMAIL_RE.sub("", candidate).strip(" -|,;/")
        if _looks_like_urlish_name(candidate):
            continue
        parts = [part for part in re.split(r"\s+", candidate) if part]
        if 1 <= len(parts) <= 4 and all(any(ch.isalpha() for ch in part) for part in parts):
            return " ".join(parts)[:255]
    fallback = str(channel_title or "").strip()
    return fallback[:255] if fallback else None


def _resolve_auto_creator_email(channel_description: str | None, video_description: str | None) -> str | None:
    return _extract_creator_email(channel_description) or _extract_creator_email(video_description)


def _resolve_creator_email_with_source(
    channel_description: str | None,
    video_descriptions: List[str] | None = None,
    fallback_video_description: str | None = None,
) -> tuple[str | None, str | None]:
    channel_email = _extract_creator_email(channel_description)
    if channel_email:
        return channel_email, "channel_desc"
    for description in video_descriptions or []:
        video_email = _extract_creator_email(description)
        if video_email:
            return video_email, "video_desc"
    fallback_email = _extract_creator_email(fallback_video_description)
    if fallback_email:
        return fallback_email, "video_desc"
    return None, None


def _resolve_auto_creator_name(
    channel_description: str | None,
    video_description: str | None,
    channel_title: str | None,
) -> str | None:
    from_channel = _extract_creator_name(channel_description, None)
    if from_channel:
        return from_channel
    from_video = _extract_creator_name(video_description, None)
    if from_video:
        return from_video
    fallback = str(channel_title or "").strip()
    return fallback[:255] if fallback else None


_CREATOR_FIELD_UNSET = object()


def _normalize_manual_creator_name(value, channel_title: str | None) -> str | None:
    candidate = str(value or "").strip()
    if not candidate:
        return None
    if _looks_like_urlish_name(candidate):
        fallback = str(channel_title or "").strip()
        return fallback[:255] if fallback else None
    return candidate[:255]


def _normalize_manual_creator_email(value) -> str | None:
    candidate = str(value or "").strip()
    if not candidate:
        return None
    if "@" not in candidate or "." not in candidate:
        return None
    return candidate[:255]


def _update_existing_creator_fields(conn, row_id, *, creator_name=_CREATOR_FIELD_UNSET, creator_email=_CREATOR_FIELD_UNSET) -> bool:
    assignments = []
    params = []
    if creator_name is not _CREATOR_FIELD_UNSET:
        assignments.append("creator_name = ?")
        params.append(creator_name)
    if creator_email is not _CREATOR_FIELD_UNSET:
        assignments.append("creator_email = ?")
        params.append(creator_email)
    if not assignments:
        return False
    conn.execute(
        f"""
        UPDATE youtube_videos
        SET {", ".join(assignments)}
        WHERE id = ?
        """,
        params + [row_id],
    )
    return True


def _json_error(error: str, message: str, status: int):
    return jsonify({"error": error, "message": message}), status


def _coerce_video_pk(value):
    try:
        return int(value)
    except Exception:
        return value


def _increment_enrichment_counter(quota_counter: Optional[Dict[str, int]], amount: int = 1) -> None:
    if quota_counter is not None:
        quota_counter["enrichment_read_calls"] = int(quota_counter.get("enrichment_read_calls") or 0) + max(0, int(amount or 0))


def _increment_enrichment_method_counter(
    quota_counter: Optional[Dict[str, int]],
    method: str,
    amount: int = 1,
) -> None:
    if quota_counter is None:
        return
    clean_method = str(method or "").strip()
    if not clean_method:
        return
    methods = quota_counter.setdefault("enrichment_calls_by_method", {})
    methods[clean_method] = int(methods.get(clean_method) or 0) + max(0, int(amount or 0))


def _fetch_video_details(
    video_ids: List[str],
    *,
    quota_feature: str = "discovery_enrichment",
    quota_counter: Optional[Dict[str, int]] = None,
) -> Dict[str, Dict[str, Any]]:
    clean_ids = [str(video_id or "").strip() for video_id in video_ids if str(video_id or "").strip()]
    if not clean_ids:
        return {}
    details: Dict[str, Dict[str, Any]] = {}
    for i in range(0, len(clean_ids), 50):
        chunk = clean_ids[i : i + 50]
        _increment_enrichment_counter(quota_counter)
        _increment_enrichment_method_counter(quota_counter, "videos.list")
        payload = _youtube_get_json(
            "videos",
            {
                "part": "snippet,contentDetails,statistics",
                "id": ",".join(chunk),
            },
            timeout=10,
            require_auth=False,
            quota_feature=quota_feature,
            quota_method="videos.list",
        )
        for item in payload.get("items") or []:
            video_id = str(item.get("id") or "").strip()
            if not video_id:
                continue
            snippet = item.get("snippet") or {}
            content_details = item.get("contentDetails") or {}
            statistics = item.get("statistics") or {}
            try:
                duration_seconds = _parse_duration_iso8601(content_details.get("duration") or "")
            except Exception:
                duration_seconds = 0

            def _to_int(value):
                try:
                    return int(value)
                except Exception:
                    return None

            details[video_id] = {
                "duration_seconds": duration_seconds or None,
                "description": snippet.get("description") or "",
                "title": snippet.get("title") or "",
                "channel_id": str(snippet.get("channelId") or "").strip(),
                "published_at": str(snippet.get("publishedAt") or "").strip(),
                "thumbnail_url": (
                    ((snippet.get("thumbnails") or {}).get("maxres") or {}).get("url")
                    or ((snippet.get("thumbnails") or {}).get("standard") or {}).get("url")
                    or ((snippet.get("thumbnails") or {}).get("high") or {}).get("url")
                    or ((snippet.get("thumbnails") or {}).get("medium") or {}).get("url")
                    or ((snippet.get("thumbnails") or {}).get("default") or {}).get("url")
                    or ""
                ),
                "view_count": _to_int(statistics.get("viewCount")),
                "like_count": _to_int(statistics.get("likeCount")),
                "comment_count": _to_int(statistics.get("commentCount")),
            }
    return details


def diagnose_channel(
    channel_id: str,
    *,
    video_meta: Optional[Dict[str, Any]] = None,
    quota_counter: Optional[Dict[str, int]] = None,
    channel_meta: Optional[Dict[str, Any]] = None,
    subscriber_info: Optional[Dict[str, Any]] = None,
    recent_uploads: Optional[List[Dict[str, Any]]] = None,
    stats_map: Optional[Dict[str, Dict[str, Any]]] = None,
    min_longform_seconds: int = LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_SECONDS,
    short_max_seconds: int = LEAD_DISCOVERY_DEFAULT_SHORT_MAX_SECONDS,
    email_video_description_limit: int = LEAD_DISCOVERY_EMAIL_VIDEO_DESCRIPTION_LIMIT,
    count_unknown_as_short: bool = False,
    resolve_email: bool = True,
    quota_feature: str = "discovery_enrichment",
) -> Dict[str, Any]:
    resolved_channel_id = str(channel_id or "").strip()
    if not resolved_channel_id:
        raise YoutubeApiError("Channel not found on YouTube")

    channel_lookup_url = f"https://www.youtube.com/channel/{resolved_channel_id}"
    if channel_meta is None:
        _increment_enrichment_counter(quota_counter)
        _increment_enrichment_method_counter(quota_counter, "channels.list")
        channel_meta = get_channel_metadata(channel_lookup_url, quota_feature=quota_feature)
    if subscriber_info is None:
        _increment_enrichment_counter(quota_counter)
        _increment_enrichment_method_counter(quota_counter, "channels.list")
        subscriber_map = fetch_channel_subscriber_counts([resolved_channel_id], quota_feature=quota_feature)
        subscriber_info = subscriber_map.get(resolved_channel_id) or {}
    if recent_uploads is None:
        recent_uploads = _collect_recent_uploads(
            channel_meta["uploads_playlist_id"],
            limit=UPLOAD_SAMPLE_SIZE,
            quota_counter=quota_counter,
            quota_feature=quota_feature,
        )
    video_ids = [item.get("video_id") for item in recent_uploads if item.get("video_id")]
    if stats_map is None:
        stats_map = _fetch_video_details(video_ids, quota_counter=quota_counter, quota_feature=quota_feature)
    sweetspot = _select_sweetspot_from_uploads(recent_uploads, stats_map)

    now_utc = datetime.now(timezone.utc)
    longform_last_60d = 0
    shorts_last_15d = 0
    shorts_last_90d = 0
    latest_short_dt = None
    latest_upload_dt = None
    min_longform_seconds = max(0, int(min_longform_seconds or 0))
    short_max_seconds = max(0, int(short_max_seconds or 0))
    face_check_video_samples: List[Dict[str, str]] = []
    for item in recent_uploads:
        video_id = str(item.get("video_id") or "").strip()
        published_at = _parse_yt_timestamp(item.get("published_at"))
        if published_at and (latest_upload_dt is None or published_at > latest_upload_dt):
            latest_upload_dt = published_at
        duration_seconds = (stats_map.get(video_id) or {}).get("duration_seconds")
        try:
            duration_value = int(duration_seconds or 0)
        except (TypeError, ValueError):
            duration_value = 0
        thumbnail_url = str((stats_map.get(video_id) or {}).get("thumbnail_url") or "").strip()
        if duration_value >= 300 and len(face_check_video_samples) < 6:
            face_check_video_samples.append({
                "video_id": video_id,
                "thumbnail_url": thumbnail_url,
                "title": str((stats_map.get(video_id) or {}).get("title") or item.get("title") or "").strip(),
                "duration_seconds": duration_value,
                "published_at": str(item.get("published_at") or "").strip(),
            })
        if duration_value <= short_max_seconds and (duration_value > 0 or count_unknown_as_short):
            if published_at and (latest_short_dt is None or published_at > latest_short_dt):
                latest_short_dt = published_at
            if published_at and published_at >= now_utc - timedelta(days=SHORTS_WINDOW_DAYS):
                shorts_last_15d += 1
            if published_at and published_at >= now_utc - timedelta(days=90):
                shorts_last_90d += 1
            continue
        if duration_value and duration_value > min_longform_seconds and published_at and published_at >= now_utc - timedelta(days=LONGFORM_WINDOW_DAYS):
            longform_last_60d += 1

    subscriber_count = subscriber_info.get("subscriber_count")
    gate_subscriber = _subscriber_gate(subscriber_count)
    gate_cadence = "aktif" if longform_last_60d >= LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_60D else "aktif_degil"
    channel_title = (
        subscriber_info.get("channel_title")
        or (video_meta or {}).get("channel_title")
        or None
    )
    channel_description = subscriber_info.get("channel_description")
    creator_name = _resolve_auto_creator_name(
        channel_description,
        (video_meta or {}).get("description"),
        channel_title,
    )
    recent_video_titles = [
        str(
            (stats_map.get(str(item.get("video_id") or "").strip()) or {}).get("title")
            or item.get("title")
            or ""
        ).strip()
        for item in recent_uploads[:5]
        if str(item.get("video_id") or "").strip()
    ]
    recent_video_descriptions = [
        str((stats_map.get(str(item.get("video_id") or "").strip()) or {}).get("description") or "")
        for item in recent_uploads[: max(0, int(email_video_description_limit or 0))]
        if str(item.get("video_id") or "").strip()
    ]
    creator_email = None
    email_source = None
    if resolve_email:
        creator_email, email_source = _resolve_creator_email_with_source(
            channel_description,
            recent_video_descriptions,
            (video_meta or {}).get("description"),
        )
    return {
        "channel_id": resolved_channel_id,
        "channel_title": channel_title,
        "channel_description": channel_description,
        "is_clinician": _has_clinical_credential(channel_title, channel_description),
        "recent_video_titles": [title for title in recent_video_titles if title],
        "subscriber_count": subscriber_count,
        "creator_name": creator_name,
        "creator_email": creator_email,
        "email_source": email_source,
        "eligible": gate_subscriber != "hedef_disi" and gate_cadence == "aktif",
        "gate_subscriber": gate_subscriber,
        "gate_cadence": gate_cadence,
        "longform_last_60d": longform_last_60d,
        "shorts_last_15d": shorts_last_15d,
        "shorts_last_90d": shorts_last_90d,
        "shorts_color": "yellow" if shorts_last_15d >= 7 else "green",
        "shorts_window": "last_15_days",
        "latest_short_date": latest_short_dt.isoformat().replace("+00:00", "Z") if latest_short_dt else None,
        "last_upload_at": latest_upload_dt.isoformat().replace("+00:00", "Z") if latest_upload_dt else None,
        "already_posting_shorts": shorts_last_15d > 8,
        "sweetspot_score": sweetspot.get("score") if sweetspot else None,
        "best_source_video_id": sweetspot.get("video_id") if sweetspot else None,
        "best_source_video_title": sweetspot.get("title") if sweetspot else None,
        "best_source_video_minutes": sweetspot.get("minutes") if sweetspot else None,
        "_email_candidate_descriptions": recent_video_descriptions,
        "face_check_video_samples": face_check_video_samples,
    }


def _coerce_int_param(value: Any, default: int, *, minimum: int = 0, maximum: Optional[int] = None) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _normalize_discovery_keywords(raw_keywords: Any) -> List[str]:
    if isinstance(raw_keywords, list):
        values = raw_keywords
    else:
        values = re.split(r"[\n,;]+", str(raw_keywords or ""))
    keywords: List[str] = []
    seen = set()
    for value in values:
        keyword = " ".join(str(value or "").strip().split())
        if not keyword or discovery_text_is_blocked(keyword):
            continue
        key = keyword.lower()
        if key in seen:
            continue
        seen.add(key)
        keywords.append(keyword[:120])
    return keywords[:LEAD_DISCOVERY_MAX_KEYWORDS]


def _generate_lead_discovery_keywords(niche: str, max_keywords: int, lang: str) -> List[str]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    prompt = (
        "Generate YouTube search keywords for finding creator channels in this niche.\n"
        "Return JSON only: {\"keywords\":[...]}.\n"
        f"Language code: {lang or 'en'}\n"
        f"Maximum keywords: {max_keywords}\n"
        f"Niche: {niche}"
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You create concise YouTube discovery search keywords."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.35,
    )
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
        return _normalize_discovery_keywords(payload.get("keywords"))[:max_keywords]
    except Exception:
        return _normalize_discovery_keywords(content)[:max_keywords]


def _discovery_search_published_after(
    *,
    recency_days: int = DISCOVERY_SEARCH_RECENCY_DAYS,
    now_utc: Optional[datetime] = None,
) -> str:
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=max(1, int(recency_days)))
    return cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")


def _search_youtube_channels_for_keyword(
    keyword: str,
    *,
    max_results: int,
    lang: str,
    region: str,
    video_duration: str,
    published_after: str,
) -> tuple[List[Dict[str, str]], int]:
    params: Dict[str, Any] = {
        "part": "snippet,id",
        "q": keyword,
        "type": "video",
        "publishedAfter": published_after,
        "videoDuration": video_duration,
        "maxResults": max_results,
        "order": "relevance",
    }
    if lang:
        params["relevanceLanguage"] = lang
    if region:
        params["regionCode"] = region
    payload = _youtube_get_json(
        "search",
        params,
        timeout=10,
        quota_feature="discovery_search",
        quota_method="search.list",
    )
    candidates: List[Dict[str, str]] = []
    items = payload.get("items") or []
    for item in items:
        snippet = item.get("snippet") or {}
        channel_id = str(snippet.get("channelId") or "").strip()
        if not channel_id:
            continue
        candidates.append(
            {
                "channel_id": channel_id,
                "channel_title": str(snippet.get("channelTitle") or "").strip(),
                "matched_keyword": keyword,
            }
        )
    return candidates, len(items)


def _sweetspot_score_for_minutes(minutes: float) -> Optional[int]:
    if minutes < 5:
        return None
    if minutes < 10:
        return 60
    if minutes < 15:
        return 100
    if minutes < 20:
        return 85
    if minutes < 25:
        return 80
    if minutes < 30:
        return 55
    if minutes < 35:
        return 30
    return 5


def _longform_uploads_from_uploads(recent_uploads: List[Dict[str, Any]], stats_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    longform: List[Dict[str, Any]] = []
    for item in recent_uploads or []:
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            continue
        details = stats_map.get(video_id) or {}
        try:
            duration_seconds = float(details.get("duration_seconds") or 0)
        except (TypeError, ValueError):
            duration_seconds = 0
        if duration_seconds < SOURCE_VIDEO_MIN_SECONDS:
            continue
        longform.append(item)
    return longform


def _select_sweetspot_from_uploads(recent_uploads: List[Dict[str, Any]], stats_map: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    ranked_uploads = _longform_uploads_from_uploads(recent_uploads, stats_map)[:SOURCE_VIDEO_RANKING_LIMIT]
    for candidate in _sweetspot_candidates_from_uploads(ranked_uploads, stats_map, limit=SOURCE_VIDEO_RANKING_LIMIT):
        score = candidate.get("score")
        if score is None:
            continue
        if best is None:
            best = candidate
            continue
        best_dt = best.get("published_at")
        candidate_dt = candidate.get("published_at")
        if int(score or 0) > int(best.get("score") or 0):
            best = candidate
        elif int(score or 0) == int(best.get("score") or 0):
            if candidate_dt and best_dt and candidate_dt > best_dt:
                best = candidate
            elif candidate_dt and not best_dt:
                best = candidate
            elif not candidate_dt and not best_dt and int(candidate.get("recent_index") or 999) < int(best.get("recent_index") or 999):
                best = candidate
    if not best:
        return None
    return {
        "video_id": best["video_id"],
        "title": best.get("title") or "",
        "canonical_url": best["canonical_url"],
        "minutes": best["minutes"],
        "score": best["score"],
        "duration_seconds": best.get("duration_seconds"),
        "thumbnail_url": best.get("thumbnail_url") or "",
        "published_at_raw": best.get("published_at_raw") or "",
    }


def _sweetspot_candidates_from_uploads(
    recent_uploads: List[Dict[str, Any]],
    stats_map: Dict[str, Dict[str, Any]],
    *,
    limit: int = SOURCE_VIDEO_RANKING_LIMIT,
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    for index, item in enumerate((recent_uploads or [])[: max(0, int(limit or 0))]):
        video_id = str(item.get("video_id") or "").strip()
        if not video_id:
            continue
        details = stats_map.get(video_id) or {}
        try:
            duration_seconds = float(details.get("duration_seconds") or 0)
        except (TypeError, ValueError):
            duration_seconds = 0
        minutes = duration_seconds / 60.0 if duration_seconds > 0 else 0
        score = _sweetspot_score_for_minutes(minutes)
        published_at = _parse_yt_timestamp(item.get("published_at"))
        thumbnail_url = (
            str(details.get("thumbnail_url") or "").strip()
            or str(item.get("thumbnail_url") or "").strip()
        )
        candidates.append(
            {
                "video_id": video_id,
                "title": str(details.get("title") or item.get("title") or "").strip(),
                "canonical_url": f"https://www.youtube.com/watch?v={video_id}",
                "minutes": round(minutes, 2),
                "duration_seconds": int(duration_seconds or 0),
                "score": int(score) if score is not None else None,
                "thumbnail_url": thumbnail_url,
                "published_at": published_at,
                "published_at_raw": str(item.get("published_at") or "").strip(),
                "recent_index": index,
            }
        )
    return candidates


def select_source_video_for_channel(youtube_channel_id: str) -> Optional[Dict[str, Any]]:
    clean_channel_id = str(youtube_channel_id or "").strip()
    if not clean_channel_id:
        return None
    channel_meta = get_channel_metadata(f"https://www.youtube.com/channel/{clean_channel_id}")
    uploads_playlist_id = str(channel_meta.get("uploads_playlist_id") or "").strip()
    if not uploads_playlist_id:
        return None
    recent_uploads = _collect_recent_uploads(uploads_playlist_id, limit=SOURCE_VIDEO_LOOKBACK_LIMIT)
    video_ids = [str(item.get("video_id") or "").strip() for item in recent_uploads if str(item.get("video_id") or "").strip()]
    stats_map = _fetch_video_details(video_ids)
    return _select_sweetspot_from_uploads(recent_uploads, stats_map)


def select_source_video_candidates_for_channel(youtube_channel_id: str) -> Dict[str, Any]:
    clean_channel_id = str(youtube_channel_id or "").strip()
    if not clean_channel_id:
        return {"auto_pick": None, "candidates": []}
    channel_meta = get_channel_metadata(f"https://www.youtube.com/channel/{clean_channel_id}")
    uploads_playlist_id = str(channel_meta.get("uploads_playlist_id") or "").strip()
    if not uploads_playlist_id:
        return {"auto_pick": None, "candidates": []}
    recent_uploads = _collect_recent_uploads(uploads_playlist_id, limit=SOURCE_VIDEO_LOOKBACK_LIMIT)
    video_ids = [str(item.get("video_id") or "").strip() for item in recent_uploads if str(item.get("video_id") or "").strip()]
    stats_map = _fetch_video_details(video_ids)
    longform_uploads = _longform_uploads_from_uploads(recent_uploads, stats_map)
    candidates = _sweetspot_candidates_from_uploads(longform_uploads, stats_map, limit=SOURCE_VIDEO_PICKER_LIMIT)
    auto_pick = _select_sweetspot_from_uploads(recent_uploads, stats_map)
    auto_video_id = str((auto_pick or {}).get("video_id") or "")
    for candidate in candidates:
        candidate["is_auto_pick"] = bool(auto_video_id and candidate.get("video_id") == auto_video_id)
        candidate["is_eligible"] = candidate.get("score") is not None
        candidate["is_ranked_for_auto"] = int(candidate.get("recent_index") or 0) < SOURCE_VIDEO_RANKING_LIMIT
        candidate.pop("published_at", None)
    return {"auto_pick": auto_pick, "candidates": candidates}


def _ensure_discovery_icp_llm_usage_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_icp_llm_usage (
            id BIGSERIAL PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            run_id BIGINT,
            model VARCHAR NOT NULL,
            purpose VARCHAR NOT NULL DEFAULT 'icp_classify',
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    columns = table_columns(conn, "discovery_icp_llm_usage")
    if "purpose" not in columns:
        conn.execute(
            """
            ALTER TABLE discovery_icp_llm_usage
            ADD COLUMN purpose VARCHAR NOT NULL DEFAULT 'icp_classify'
            """
        )


def _log_discovery_exception(message: str, *args: Any) -> None:
    if has_app_context():
        current_app.logger.exception(message, *args)


def _store_discovery_icp_llm_usage(
    *,
    run_id: Optional[int],
    response: Any,
    purpose: str = "icp_classify",
    model: Optional[str] = None,
    conn: Any = None,
) -> None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    input_tokens = int(
        getattr(usage, "prompt_tokens", None)
        or getattr(usage, "input_tokens", None)
        or 0
    )
    output_tokens = int(
        getattr(usage, "completion_tokens", None)
        or getattr(usage, "output_tokens", None)
        or 0
    )
    owns_conn = conn is None
    try:
        if owns_conn:
            conn = get_db()
        _ensure_discovery_icp_llm_usage_table(conn)
        conn.execute(
            """
            INSERT INTO discovery_icp_llm_usage (
                run_id, model, purpose, input_tokens, output_tokens, created_at
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            [run_id, str(model or OPENAI_MODEL), str(purpose or "unknown")[:80], input_tokens, output_tokens],
        )
        if owns_conn:
            conn.commit()
    except Exception:
        if owns_conn and conn:
            try:
                conn.rollback()
            except Exception:
                pass
        _log_discovery_exception("Could not record discovery ICP LLM usage")
    finally:
        if owns_conn and conn:
            conn.close()


def _classify_lead_discovery_icp(niche: str, row: Dict[str, Any], *, run_id: Optional[int] = None) -> Dict[str, Any]:
    if not _openai_client:
        return {"icp_fit": None, "icp_reason": "OpenAI is not configured."}
    channel_title = str(row.get("channel_title") or "")
    channel_description = str(row.get("channel_description") or "")[:1400]
    recent_video_titles = row.get("recent_video_titles") or []
    if not isinstance(recent_video_titles, list):
        recent_video_titles = []
    recent_video_titles_text = "; ".join(str(title or "").strip() for title in recent_video_titles[:5] if str(title or "").strip())
    subscriber_count = row.get("subscriber_count")
    longform_60d = row.get("longform_last_60d")
    shorts_15d = row.get("shorts_last_15d")
    sweetspot_score = row.get("sweetspot_score")
    sweetspot_minutes = row.get("best_source_video_minutes")
    prompt = (
        "Decide if this channel fits the target. Return JSON only:\n"
        "{\"icp_fit\":true|false,\"reason\":\"one short sentence\"}.\n\n"
        "INCLUDE (icp_fit true) when most hold:\n"
        "- A single identifiable person's channel (personal brand; name/description points to a human)\n"
        "- A single doctor who is the face of their own practice counts as a personal brand\n"
        "- Talking-to-camera long-form educational / teaching / guidance content\n"
        "- An independent creator growing their channel (educator, coach, consultant, therapist, faith/spiritual guide, expert). Selling a product is NOT required.\n"
        "- Content is in English.\n\n"
        "EXCLUDE (icp_fit false) if ANY hold:\n"
        "- Company, organization, official body, .org/advocacy group\n"
        "- TV channel, news outlet, media brand (e.g. BBC, TED)\n"
        "- Agency-managed big brand; multi-host / corporate / brand account\n"
        "- Podcast network, production company\n"
        "- Faceless, compilation, music, gaming, kids, reaction content. Kids content means content made FOR children; a pediatrician or clinician speaking to parents/adults is allowed.\n"
        "- Hospital or multi-doctor clinic channels\n"
        "- Not a personal brand and only a generic/role email (press@, podcast@, info@, ...@a-company)\n"
        "- Content language is not English (e.g. Turkish, Spanish)\n\n"
        f"Channel title: {channel_title}\n"
        f"Description: {channel_description}\n"
        f"Recent video titles: {recent_video_titles_text}\n"
        f"Subscribers: {subscriber_count} | Longform last 60d: {longform_60d} | Shorts last 15d: {shorts_15d}\n"
        f"Demo sweet-spot score: {sweetspot_score} ({sweetspot_minutes} min)\n\n"
        "Notes:\n"
        "- Preferred audience is US / English-speaking; if you can't determine the country, do NOT exclude on that alone.\n"
        "- If the sweet-spot score is missing/low, the demo-source material is weak — mention it in the reason.\n"
        "- Very high subscriber counts usually mean a corporate/brand/agency channel — be skeptical unless there's clear evidence of a solo personal brand."
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": (
                    "You classify YouTube channels for B2B lead discovery. Target: solo, single-person, "
                    "talking-to-camera creators trying to grow their channel / personal brand — educators, "
                    "coaches, consultants, therapists, faith/spiritual guides, independent experts. Content "
                    "language MUST be English and aimed mainly at a US / English-speaking audience. They do "
                    "NOT need to sell anything — wanting to grow the channel is enough. Absolutely EXCLUDE: "
                    "companies, organizations, TV/news channels, media brands, agency-managed big brands, "
                    ".org/advocacy groups, podcast networks, production companies, multi-host/brand accounts, "
                    "faceless/compilation/music/gaming/kids/reaction channels. A single doctor who is the face of "
                    "their own practice is a personal brand. Kids content means content made FOR children; pediatric "
                    "clinicians speaking to parents/adults are allowed. Exclude hospitals and multi-doctor clinics."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.1,
    )
    _store_discovery_icp_llm_usage(run_id=run_id, response=response, purpose="icp_classify")
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
    except Exception:
        return {"icp_fit": None, "icp_reason": "parse_error"}
    reason = str(payload.get("reason") or "").strip()[:220]
    try:
        sweetspot_value = int(sweetspot_score)
    except (TypeError, ValueError):
        sweetspot_value = None
    if (sweetspot_value is None or sweetspot_value <= 5) and "weak" not in reason.lower():
        reason = (reason + " Weak demo-source material from recent video durations.").strip()[:220]
    raw_fit = payload.get("icp_fit")
    if isinstance(raw_fit, bool):
        icp_fit = raw_fit
    else:
        icp_fit = None
        reason = reason or "parse_error"
    return {
        "icp_fit": icp_fit,
        "icp_reason": reason,
    }


def _classify_new_discovery_content_category(
    row: Dict[str, Any],
    *,
    categories: List[str],
) -> None:
    """Attach content-only classification fields while preserving keyword category provenance."""
    if row.get("icp_fit") is not True:
        return
    channel_id = str(row.get("channel_id") or "").strip()
    if not channel_id:
        row["content_category_classification_error"] = "missing_channel_id"
        return
    if not _openai_client:
        row["content_category_classification_error"] = "OpenAI is not configured."
        return
    try:
        assignments = classify_discovery_channel_categories(
            _openai_client,
            model=CONTENT_CATEGORY_MODEL,
            channels=[{
                "id": channel_id,
                "channel_title": row.get("channel_title"),
                "channel_description": row.get("channel_description"),
                "recent_video_titles": row.get("recent_video_titles") or [],
            }],
            categories=categories,
        )
        result = assignments.get(channel_id)
        if not result:
            raise ValueError("classifier returned no valid assignment")
        row["content_category"] = result["category"]
        row["content_category_reason"] = result["reason"]
        row["commercial_or_org"] = bool(result["commercial_or_org"])
        row["commercial_or_org_reason"] = result["commercial_reason"]
        row["content_category_classification_error"] = ""
    except Exception as exc:
        current_app.logger.exception("Content category classification failed for channel=%s", channel_id)
        row["content_category_classification_error"] = str(exc or exc.__class__.__name__)[:1000]


def _apply_discovery_category_topic_gate(
    category: str,
    row: Dict[str, Any],
    *,
    run_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Fail closed for the menopause discovery category using its niche classifier."""
    if str(category or "").strip().casefold() != MENOPAUSE_DISCOVERY_CATEGORY.casefold():
        return row
    titles = row.get("recent_video_titles") or []
    if not isinstance(titles, list):
        titles = []
    title_inputs = [
        {"title": " ".join(str(title or "").split()), "format": "long"}
        for title in titles[:15]
        if str(title or "").strip()
    ]
    try:
        conn = get_db_readonly()
        try:
            channel_id = str(row.get("channel_id") or row.get("youtube_channel_id") or "").strip()
            override_row = conn.execute(
                """
                SELECT category_topic_admin_override
                FROM discovery_leads
                WHERE youtube_channel_id=? LIMIT 1
                """,
                [channel_id],
            ).fetchone() if channel_id else None
            definition = load_niche_definition(conn, slug=MENOPAUSE_NICHE_SLUG)
        finally:
            conn.close()
        if row.get("category_topic_admin_override") is True or (override_row and override_row[0] is True):
            row.update({
                "category_topic_status": "kept",
                "category_topic_reason": "Admin override: keep in menopause category.",
                "category_topic_tag": "",
                "category": MENOPAUSE_DISCOVERY_CATEGORY,
            })
            return row
        if not definition:
            raise RuntimeError("Menopause niche definition is unavailable.")
        result, response = classify_niche_focus(
            definition=definition,
            channel_title=str(row.get("channel_title") or ""),
            channel_description=str(row.get("channel_description") or ""),
            titles=title_inputs,
        )
        _store_discovery_icp_llm_usage(
            run_id=run_id,
            response=response,
            purpose="category_topic_gate",
            model="gpt-4.1-mini",
        )
        primary_focus = str(result.get("primary_focus") or "other")
        kept = primary_focus == MENOPAUSE_PRIMARY_FOCUS
        row.update({
            "primary_focus": primary_focus,
            "category_topic_status": "kept" if kept else "off_topic",
            "category_topic_reason": str(result.get("reason") or "")[:500],
            "category_topic_tag": "" if kept else "off_topic_for_category",
            "category": MENOPAUSE_DISCOVERY_CATEGORY if kept else "",
        })
    except Exception as exc:
        current_app.logger.exception(
            "Discovery category topic gate failed channel_id=%s",
            row.get("channel_id"),
        )
        row.update({
            "primary_focus": "",
            "category_topic_status": "error",
            "category_topic_reason": str(exc or "topic gate failed")[:500],
            "category_topic_tag": "",
            "category": "",
        })
    return row


def _normalize_discovery_category_name(value: object) -> str:
    return " ".join(str(value or "").strip().split())[:120]


def _normalized_discovery_name(value: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).split())


def _medical_discovery_rejection_reason(
    category: Any,
    keyword: Any,
    *,
    blocked_categories: Optional[List[str]] = None,
) -> str:
    category_text = _normalized_discovery_name(category)
    keyword_text = _normalized_discovery_name(keyword)
    for term in MEDICAL_DISCOVERY_OFF_FOCUS_TERMS:
        normalized_term = _normalized_discovery_name(term)
        if normalized_term and (normalized_term in category_text or normalized_term in keyword_text):
            return f"off_focus:{term}"
    blocked_names = {_normalized_discovery_name(item) for item in (blocked_categories or []) if item}
    if category_text and category_text in blocked_names:
        return "blocked_category_status"
    word_count = len(re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)?", str(keyword or "")))
    if keyword and not DISCOVERY_KEYWORD_MIN_WORDS <= word_count <= DISCOVERY_KEYWORD_MAX_WORDS:
        return f"keyword_word_count:{word_count}"
    return ""


def _filter_medical_category_keyword_items(
    items: List[Dict[str, str]],
    *,
    blocked_categories: Optional[List[str]] = None,
) -> tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    kept: List[Dict[str, str]] = []
    rejected: List[Dict[str, str]] = []
    for item in items:
        reason = _medical_discovery_rejection_reason(
            item.get("category"), item.get("keyword"), blocked_categories=blocked_categories
        )
        if reason:
            rejected_item = {
                "category": str(item.get("category") or ""),
                "keyword": str(item.get("keyword") or ""),
                "reason": reason,
            }
            rejected.append(rejected_item)
            current_app.logger.warning("Medical discovery hard filter rejected %s", rejected_item)
            continue
        kept.append(item)
    return kept, rejected


def ensure_discovery_category_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_categories (
            id BIGSERIAL PRIMARY KEY,
            name VARCHAR NOT NULL UNIQUE,
            persona TEXT,
            status VARCHAR NOT NULL DEFAULT 'active',
            source VARCHAR NOT NULL DEFAULT 'backfill',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            decided_at TIMESTAMP
        )
        """
    )
    category_columns = table_columns(conn, "discovery_categories")
    if category_columns and "persona" not in category_columns:
        conn.execute("ALTER TABLE discovery_categories ADD COLUMN persona TEXT")
    keyword_columns = table_columns(conn, "keyword_queue")
    if keyword_columns and "category_id" not in keyword_columns:
        conn.execute("ALTER TABLE keyword_queue ADD COLUMN category_id BIGINT")
    _ensure_discovery_run_keyword_stats_table(conn)
    stats_columns = table_columns(conn, "discovery_run_keyword_stats")
    if stats_columns and "category_id" not in stats_columns:
        conn.execute("ALTER TABLE discovery_run_keyword_stats ADD COLUMN category_id BIGINT")
    _ensure_discovery_icp_llm_usage_table(conn)


def _get_or_create_discovery_category(conn, name: object, *, source: str = "backfill", status: str = "active", persona: object = "") -> Optional[int]:
    clean_name = _normalize_discovery_category_name(name)
    if not clean_name:
        return None
    clean_persona = " ".join(str(persona or "").strip().split())[:500]
    row = conn.execute("SELECT id FROM discovery_categories WHERE lower(name) = lower(?) LIMIT 1", [clean_name]).fetchone()
    if row:
        if clean_persona:
            conn.execute(
                "UPDATE discovery_categories SET persona = ? WHERE id = ? AND (persona IS NULL OR trim(persona) = '')",
                [clean_persona, row[0]],
            )
        return int(row[0])
    inserted = conn.execute(
        """
        INSERT INTO discovery_categories (name, persona, status, source, created_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT (name) DO NOTHING
        RETURNING id
        """,
        [clean_name, clean_persona, status, source],
    ).fetchone()
    if inserted:
        return int(inserted[0])
    row = conn.execute("SELECT id FROM discovery_categories WHERE lower(name) = lower(?) LIMIT 1", [clean_name]).fetchone()
    return int(row[0]) if row else None


def _load_discovery_categories(conn, *, statuses: Optional[set[str]] = None) -> List[Dict[str, Any]]:
    ensure_discovery_category_schema(conn)
    if statuses:
        placeholders = ",".join(["?"] * len(statuses))
        rows = conn.execute(
            f"""
            SELECT id, name, status, source, created_at, decided_at, persona
            FROM discovery_categories
            WHERE status IN ({placeholders})
            ORDER BY id ASC
            """,
            list(statuses),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, name, status, source, created_at, decided_at, persona
            FROM discovery_categories
            ORDER BY id ASC
            """
        ).fetchall()
    return [
        {
            "id": int(row[0]),
            "name": str(row[1] or "").strip(),
            "status": str(row[2] or "").strip(),
            "source": str(row[3] or "").strip(),
            "created_at": row[4],
            "decided_at": row[5],
            "persona": str(row[6] or "").strip(),
        }
        for row in rows
    ]


def ensure_starting_discovery_categories(conn) -> Dict[str, int]:
    ensure_discovery_category_schema(conn)
    category_ids: Dict[str, int] = {}
    for name in DISCOVERY_STARTING_CATEGORIES:
        category_id = _get_or_create_discovery_category(conn, name, source="backfill", status="active")
        if category_id:
            category_ids[name.lower()] = category_id
    return category_ids


def _category_keyword_rule_fallback(keyword: str) -> str:
    text = keyword.lower()
    if any(term in text for term in ["retirement", "tax", "budget", "finance", "estate", "trust", "money", "invest"]):
        return "Finance/retirement"
    if any(term in text for term in ["career", "job", "workplace"]):
        return "Career"
    if any(term in text for term in ["relationship", "marriage", "family", "boundaries", "parents"]):
        return "Relationships/family"
    if any(term in text for term in ["marketing", "digital product", "business", "niche", "creator"]):
        return "Business/marketing/digital products"
    if any(term in text for term in ["mindset", "discipline", "manifestation", "personal growth", "codependency"]):
        return "Personal development"
    if any(term in text for term in ["faith", "spiritual", "prophetic", "biblical", "prayer"]):
        return "Faith/spirituality"
    if any(term in text for term in ["parenting", "teens", "homeschool", "education", "preschool"]):
        return "Parenting/education"
    if any(term in text for term in ["health", "hormone", "perimenopause", "fatigue", "nutrition", "vagus", "adhd", "autism"]):
        return "Health & wellness coaching"
    return "Personal development"


def backfill_discovery_keyword_categories() -> Dict[str, Any]:
    """Backfill categories without keeping a database connection open during the LLM call."""
    read_conn = get_db()
    try:
        ensure_starting_discovery_categories(read_conn)
        if not table_columns(read_conn, "keyword_queue"):
            read_conn.commit()
            return {"assigned": 0, "category_counts": {}, "errors": [{"error": "keyword_queue_missing"}]}
        rows = read_conn.execute(
        """
        SELECT q.id, q.keyword, q.category_id, COALESCE(c.source, ''), COALESCE(c.status, '')
        FROM keyword_queue q
        LEFT JOIN discovery_categories c ON c.id = q.category_id
        WHERE COALESCE(q.keyword, '') <> ''
        ORDER BY q.id ASC
        """
        ).fetchall()
        existing_categories = _load_discovery_categories(read_conn)
        read_conn.commit()
    except Exception:
        read_conn.rollback()
        raise
    finally:
        read_conn.close()
    keywords = [
        {
            "id": int(row[0]),
            "keyword": str(row[1] or "").strip(),
            "category_id": row[2],
            "category_source": str(row[3] or "").strip(),
            "category_status": str(row[4] or "").strip(),
        }
        for row in rows
        if str(row[1] or "").strip()
    ]
    assignments: Dict[str, str] = {}
    if _openai_client and keywords:
        prompt = (
            "Assign every keyword to exactly one category. Use the starting categories whenever possible; "
            "create a new category only if none fit. Return STRICT JSON only: "
            "{\"assignments\":[{\"keyword\":\"...\",\"category\":\"...\"}]}.\n\n"
            f"Starting categories: {json.dumps(DISCOVERY_STARTING_CATEGORIES, ensure_ascii=False)}\n"
            f"Keywords: {json.dumps([item['keyword'] for item in keywords], ensure_ascii=False)}"
        )
        try:
            response = _openai_client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": "You classify YouTube discovery search keywords into durable business lead categories."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
            )
            _store_discovery_icp_llm_usage(run_id=None, response=response, purpose="category_backfill")
            payload = json.loads((response.choices[0].message.content or "").strip())
            for item in payload.get("assignments") or []:
                keyword = str(item.get("keyword") or "").strip().lower()
                category = _normalize_discovery_category_name(item.get("category"))
                if keyword and category:
                    assignments[keyword] = category
        except Exception:
            _log_discovery_exception("Discovery category backfill LLM assignment failed; using rule fallback")
    write_conn = get_db()
    try:
        category_counts: Dict[str, int] = {}
        category_name_by_lower = {category["name"].lower(): category["name"] for category in existing_categories}
        assigned = 0
        for item in keywords:
            if item.get("category_id"):
                continue
            keyword = item["keyword"]
            category_name = assignments.get(keyword.lower()) or _category_keyword_rule_fallback(keyword)
            category_name = category_name_by_lower.get(category_name.lower(), category_name)
            category_id = _get_or_create_discovery_category(write_conn, category_name, source="llm" if category_name.lower() not in category_name_by_lower else "backfill", status="active")
            if not category_id:
                continue
            write_conn.execute("UPDATE keyword_queue SET category_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [category_id, item["id"]])
            assigned += 1
            category_counts[category_name] = category_counts.get(category_name, 0) + 1
        write_conn.execute(
        """
        UPDATE discovery_run_keyword_stats s
        SET category_id = q.category_id,
            updated_at = CURRENT_TIMESTAMP
        FROM keyword_queue q
        LEFT JOIN discovery_categories qc ON qc.id = q.category_id
        WHERE s.keyword_queue_id = q.id
          AND q.category_id IS NOT NULL
          AND (s.category_id IS NULL OR s.category_id <> q.category_id)
          AND (
                (qc.source = 'llm' AND qc.status IN ('testing', 'kept', 'dropped'))
                OR s.category_id IS NULL
                OR NOT EXISTS (
                    SELECT 1
                    FROM discovery_categories sc
                    WHERE sc.id = s.category_id
                      AND sc.source = 'llm'
                )
              )
        """
    )
        write_conn.execute(
        """
        UPDATE discovery_run_keyword_stats s
        SET category_id = q.category_id,
            updated_at = CURRENT_TIMESTAMP
        FROM keyword_queue q
        LEFT JOIN discovery_categories qc ON qc.id = q.category_id
        WHERE lower(s.keyword) = lower(q.keyword)
          AND q.category_id IS NOT NULL
          AND qc.source = 'llm'
          AND qc.status IN ('testing', 'kept', 'dropped')
          AND s.category_id IS NULL
        """
    )
        refresh_discovery_lead_categories(write_conn)
        write_conn.commit()
        return {"assigned": assigned, "category_counts": category_counts, "errors": []}
    except Exception:
        write_conn.rollback()
        raise
    finally:
        write_conn.close()


def _load_discovery_category_metrics(conn, *, days: int = 14) -> List[Dict[str, Any]]:
    ensure_discovery_category_schema(conn)
    rows = conn.execute(
        """
        SELECT
            c.id,
            c.name,
            c.status,
            COUNT(s.id) AS keywords_searched,
            COALESCE(SUM(s.raw_results), 0) AS raw_results,
            COALESCE(SUM(s.new_candidates), 0) AS new_candidates,
            COALESCE(SUM(s.enriched), 0) AS enriched,
            COALESCE(SUM(s.icp_fit), 0) AS icp_fit,
            COALESCE(SUM(s.icp_email_found), 0) AS icp_email_found
        FROM discovery_categories c
        LEFT JOIN discovery_run_keyword_stats s
          ON s.category_id = c.id
         AND s.run_started_at >= CURRENT_TIMESTAMP - INTERVAL '14 days'
        GROUP BY c.id, c.name, c.status
        ORDER BY c.name ASC
        """
    ).fetchall()
    metrics: List[Dict[str, Any]] = []
    for row in rows:
        raw = int(row[4] or 0)
        enriched = int(row[6] or 0)
        icp_fit = int(row[7] or 0)
        new_candidates = int(row[5] or 0)
        metrics.append(
            {
                "id": int(row[0]),
                "name": str(row[1] or "").strip(),
                "status": str(row[2] or "").strip(),
                "keywords_searched": int(row[3] or 0),
                "raw": raw,
                "new": new_candidates,
                "enriched": enriched,
                "icp_fit": icp_fit,
                "icp_email_found": int(row[8] or 0),
                "icp_rate": round((icp_fit / enriched), 4) if enriched else 0,
                "freshness": round((new_candidates / raw), 4) if raw else 0,
            }
        )
    return metrics


def _load_discovery_exhaustion_signals(
    conn,
    *,
    days: int = 14,
    keyword_limit: int = 40,
    category_limit: int = 20,
) -> Dict[str, Any]:
    if not table_columns(conn, "discovery_run_keyword_stats"):
        return {"low_yield_keywords": [], "low_yield_categories": []}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).replace(tzinfo=None)
    keyword_rows = conn.execute(
        """
        SELECT
            s.keyword,
            COALESCE(c.name, '') AS category,
            COUNT(*) AS searches,
            COALESCE(SUM(s.raw_results), 0) AS raw_results,
            COALESCE(SUM(s.new_candidates), 0) AS new_candidates,
            COALESCE(SUM(s.enriched), 0) AS enriched,
            COALESCE(SUM(s.icp_email_found), 0) AS icp_email_found
        FROM discovery_run_keyword_stats s
        LEFT JOIN discovery_categories c ON c.id = s.category_id
        WHERE s.run_started_at >= ?
          AND COALESCE(s.keyword, '') <> ''
        GROUP BY s.keyword, COALESCE(c.name, '')
        HAVING COALESCE(SUM(s.raw_results), 0) > 0
           AND (
                COALESCE(SUM(s.new_candidates), 0) = 0
                OR (CAST(COALESCE(SUM(s.new_candidates), 0) AS REAL) / NULLIF(COALESCE(SUM(s.raw_results), 0), 0)) < 0.40
           )
        ORDER BY COALESCE(SUM(s.icp_email_found), 0) ASC,
                 (CAST(COALESCE(SUM(s.new_candidates), 0) AS REAL) / NULLIF(COALESCE(SUM(s.raw_results), 0), 0)) ASC,
                 COALESCE(SUM(s.raw_results), 0) DESC
        LIMIT ?
        """,
        [cutoff, max(1, int(keyword_limit))],
    ).fetchall()
    category_rows = conn.execute(
        """
        SELECT
            COALESCE(c.name, 'Uncategorized') AS category,
            COUNT(DISTINCT lower(trim(s.keyword))) AS keywords,
            COALESCE(SUM(s.raw_results), 0) AS raw_results,
            COALESCE(SUM(s.new_candidates), 0) AS new_candidates,
            COALESCE(SUM(s.enriched), 0) AS enriched,
            COALESCE(SUM(s.icp_email_found), 0) AS icp_email_found
        FROM discovery_run_keyword_stats s
        LEFT JOIN discovery_categories c ON c.id = s.category_id
        WHERE s.run_started_at >= ?
        GROUP BY COALESCE(c.name, 'Uncategorized')
        HAVING COALESCE(SUM(s.raw_results), 0) >= 50
           AND (
                COALESCE(SUM(s.new_candidates), 0) = 0
                OR (CAST(COALESCE(SUM(s.new_candidates), 0) AS REAL) / NULLIF(COALESCE(SUM(s.raw_results), 0), 0)) < 0.40
           )
        ORDER BY COALESCE(SUM(s.icp_email_found), 0) ASC,
                 (CAST(COALESCE(SUM(s.new_candidates), 0) AS REAL) / NULLIF(COALESCE(SUM(s.raw_results), 0), 0)) ASC,
                 COALESCE(SUM(s.raw_results), 0) DESC
        LIMIT ?
        """,
        [cutoff, max(1, int(category_limit))],
    ).fetchall()
    low_yield_keywords = []
    for row in keyword_rows:
        raw = int(row[3] or 0)
        new_candidates = int(row[4] or 0)
        low_yield_keywords.append(
            {
                "keyword": str(row[0] or "").strip(),
                "category": str(row[1] or "").strip(),
                "searches": int(row[2] or 0),
                "raw": raw,
                "new": new_candidates,
                "freshness": round((new_candidates / raw), 4) if raw else 0,
                "enriched": int(row[5] or 0),
                "icp_email_found": int(row[6] or 0),
            }
        )
    low_yield_categories = []
    for row in category_rows:
        raw = int(row[2] or 0)
        new_candidates = int(row[3] or 0)
        low_yield_categories.append(
            {
                "category": str(row[0] or "").strip(),
                "keywords": int(row[1] or 0),
                "raw": raw,
                "new": new_candidates,
                "freshness": round((new_candidates / raw), 4) if raw else 0,
                "enriched": int(row[4] or 0),
                "icp_email_found": int(row[5] or 0),
            }
        )
    return {"low_yield_keywords": low_yield_keywords, "low_yield_categories": low_yield_categories}


def _load_top_icp_channels_for_category_discovery(conn, *, limit: int = 10) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT dl.channel_title, dl.channel_description, dl.matched_keyword, COALESCE(c.name, '')
        FROM discovery_leads dl
        LEFT JOIN keyword_queue q ON lower(q.keyword) = lower(dl.matched_keyword)
        LEFT JOIN discovery_categories c ON c.id = q.category_id
        WHERE dl.icp_fit IS TRUE
          AND dl.first_seen_at >= CURRENT_TIMESTAMP - INTERVAL '14 days'
        ORDER BY dl.first_seen_at DESC NULLS LAST, dl.id DESC
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    return [
        {
            "channel_name": str(row[0] or "").strip()[:160],
            "description": str(row[1] or "").strip()[:300],
            "matched_keyword": str(row[2] or "").strip(),
            "category": str(row[3] or "").strip(),
        }
        for row in rows
    ]


def _normalize_category_keyword_items(raw_items: Any, *, limit: int = 20) -> List[Dict[str, str]]:
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items") or raw_items.get("keywords") or []
    if not isinstance(raw_items, list):
        return [{"keyword": keyword, "category": ""} for keyword in _normalize_seed_search_keywords(raw_items, limit=limit)]
    items: List[Dict[str, str]] = []
    seen = set()
    for raw in raw_items:
        if isinstance(raw, dict):
            keyword = " ".join(str(raw.get("keyword") or raw.get("query") or "").strip().split())[:120]
            category = _normalize_discovery_category_name(raw.get("category"))
        else:
            keyword = " ".join(str(raw or "").strip().split())[:120]
            category = ""
        lowered = keyword.lower()
        if not keyword or lowered in seen or discovery_text_is_blocked(keyword, category):
            continue
        seen.add(lowered)
        items.append({"keyword": keyword, "category": category})
        if len(items) >= limit:
            break
    return items


def _parse_category_keyword_proposals(raw_items: Any, *, limit: int = 20) -> List[Dict[str, str]]:
    """Preserve every parseable LLM proposal so rejected items remain auditable."""
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items") or raw_items.get("keywords") or []
    if not isinstance(raw_items, list):
        return _normalize_category_keyword_items(raw_items, limit=limit)
    items: List[Dict[str, str]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        keyword = " ".join(str(raw.get("keyword") or raw.get("query") or "").strip().split())[:120]
        if not keyword:
            continue
        items.append(
            {
                "keyword": keyword,
                "category": _normalize_discovery_category_name(raw.get("category")),
            }
        )
        if len(items) >= limit:
            break
    return items


_DISCOVERY_KEYWORD_VARIANT_STOPWORDS = {
    "a",
    "an",
    "and",
    "for",
    "from",
    "how",
    "in",
    "into",
    "my",
    "of",
    "on",
    "the",
    "to",
    "with",
    "without",
    "your",
}


def _discovery_keyword_variant_tokens(value: Any) -> set[str]:
    tokens = set()
    for token in re.findall(r"[a-z0-9]+", str(value or "").lower()):
        if len(token) < 3 or token in _DISCOVERY_KEYWORD_VARIANT_STOPWORDS:
            continue
        if token.endswith("ing") and len(token) > 5:
            token = token[:-3]
        elif token.endswith("tion") and len(token) > 6:
            token = token[:-4]
        elif token.endswith("s") and len(token) > 3:
            token = token[:-1]
        tokens.add(token)
    return tokens


def _is_close_discovery_keyword_variant(keyword: str, blocked_keywords: List[str]) -> bool:
    candidate_tokens = _discovery_keyword_variant_tokens(keyword)
    if len(candidate_tokens) < 2:
        return False
    for blocked in blocked_keywords:
        blocked_tokens = _discovery_keyword_variant_tokens(blocked)
        if len(blocked_tokens) < 2:
            continue
        overlap = candidate_tokens & blocked_tokens
        if len(overlap) >= 3:
            return True
        if len(overlap) >= 2 and len(overlap) >= min(len(candidate_tokens), len(blocked_tokens)):
            return True
    return False


def _filter_close_discovery_keyword_variants(
    items: List[Dict[str, str]],
    blocked_keywords: List[str],
) -> tuple[List[Dict[str, str]], List[str]]:
    kept: List[Dict[str, str]] = []
    dropped: List[str] = []
    for item in items:
        keyword = str(item.get("keyword") or "").strip()
        if keyword and _is_close_discovery_keyword_variant(keyword, blocked_keywords):
            dropped.append(keyword)
            continue
        kept.append(item)
    return kept, dropped


def _insert_category_keyword_items_into_queue(conn, items: List[Dict[str, str]], *, source: str, default_category_id: Optional[int] = None, priority: int = 100, due_now: bool = False, blocked_categories: Optional[List[str]] = None, medical_focus: bool = True) -> Dict[str, Any]:
    inserted = 0
    already_present = 0
    inserted_keywords: List[str] = []
    rejected: List[Dict[str, str]] = []
    normalized_source = str(source or "").strip().lower()
    if normalized_source in {"llm", "category_discovery", "seed"}:
        from app.video_shorts.services.discovery_automation import discovery_auto_keywords_enabled

        if not discovery_auto_keywords_enabled(conn):
            return {
                "newly_enqueued": 0,
                "already_present": 0,
                "keywords": [],
                "rejected": [],
                "disabled": True,
                "reason": "auto_keywords_disabled",
            }
    if medical_focus:
        items, rejected = _filter_medical_category_keyword_items(items, blocked_categories=blocked_categories)
    columns = table_columns(conn, "keyword_queue")
    has_category_id = "category_id" in columns
    for item in items:
        keyword = " ".join(str(item.get("keyword") or "").strip().split())[:120]
        if not keyword:
            continue
        category_id = default_category_id
        category_name = _normalize_discovery_category_name(item.get("category"))
        if category_name:
            category_id = _get_or_create_discovery_category(conn, category_name, source=source, status="active") or category_id
        existing = conn.execute(
            f"SELECT id, {'category_id' if has_category_id else 'NULL'} AS category_id FROM keyword_queue WHERE lower(keyword) = lower(?) LIMIT 1",
            [keyword],
        ).fetchone()
        if existing:
            already_present += 1
            if has_category_id and category_id and not existing[1]:
                conn.execute("UPDATE keyword_queue SET category_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", [category_id, existing[0]])
            continue
        if has_category_id:
            conn.execute(
                """
                INSERT INTO keyword_queue (
                    keyword, source, status, priority, category_id, next_run_at, created_at, updated_at
                )
                VALUES (?, ?, 'queued', ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (keyword) DO NOTHING
                """,
                [keyword, source, int(priority), category_id, bool(due_now)],
            )
        else:
            conn.execute(
                """
                INSERT INTO keyword_queue (keyword, source, status, priority, next_run_at, created_at, updated_at)
                VALUES (?, ?, 'queued', ?, CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (keyword) DO NOTHING
                """,
                [keyword, source, int(priority), bool(due_now)],
            )
        inserted += 1
        inserted_keywords.append(keyword)
    return {"newly_enqueued": inserted, "already_present": already_present, "keywords": inserted_keywords, "rejected": rejected}


def discover_daily_categories_into_queue() -> Dict[str, Any]:
    """Generate and persist daily categories using separate read and write connections."""
    from app.video_shorts.services.discovery_automation import discovery_auto_keywords_enabled

    if not discovery_auto_keywords_enabled():
        return {
            "categories": [],
            "keywords": [],
            "newly_enqueued": 0,
            "already_present": 0,
            "disabled": True,
            "errors": [{"error": "auto_keywords_disabled"}],
        }
    if not _openai_client:
        return {"categories": [], "keywords": [], "newly_enqueued": 0, "already_present": 0, "errors": [{"error": "openai_not_configured"}]}
    read_conn = get_db()
    try:
        ensure_starting_discovery_categories(read_conn)
        metrics = _load_discovery_category_metrics(read_conn, days=14)
        exhaustion = _load_discovery_exhaustion_signals(read_conn, days=14, keyword_limit=30, category_limit=12)
        top_channels = _load_top_icp_channels_for_category_discovery(read_conn, limit=10)
        blocked_statuses = set(DISCOVERY_CATEGORY_BLOCKED_STATUSES) | {"testing"}
        blocked = [category["name"] for category in _load_discovery_categories(read_conn, statuses=blocked_statuses)]
        read_conn.commit()
    except Exception:
        read_conn.rollback()
        raise
    finally:
        read_conn.close()
    prompt = (
        "Minti targets individual physicians and credentialed clinicians who teach patients on camera in long-form YouTube videos. "
        "Propose exactly 2 NEW condition-level or sub-specialty categories WITHIN the medical taxonomy below. The creator must be "
        "a physician, clinician, nurse, physical therapist, dietitian, therapist, pharmacist, or similar credentialed expert. "
        "Each category must name its parent specialty in parent_specialty and use a name formatted as 'Parent specialty — subtopic'. "
        "For each category, give exactly 3 YouTube search queries. Queries must be 3-6 words and use patient problem/symptom phrasing "
        "(for example 'knee pain after running' or 'AFib symptoms and treatment') or specialist-explains phrasing "
        "(for example 'orthopedic surgeon explains'). Do not write long video titles or close variants of searched terms. "
        "Exclude hobbies, crafts, food/cooking, gardening, product reviews, AI/business topics, faceless channels, hospitals, and "
        "multi-doctor clinic channels. Pediatric clinicians speaking to parents/adults are allowed. Do NOT propose dropped, saturated, "
        "current testing categories, or close variants. Return STRICT JSON only: "
        "{\"categories\":[{\"name\":\"...\",\"parent_specialty\":\"...\",\"persona\":\"...\",\"rationale\":\"...\",\"queries\":[\"...\",\"...\",\"...\"]}]}.\n\n"
        f"Medical taxonomy: {json.dumps(MEDICAL_DISCOVERY_SPECIALTIES, ensure_ascii=False)}\n\n"
        f"Top ICP-fit channels: {json.dumps(top_channels, ensure_ascii=False)}\n\n"
        f"Existing category metrics: {json.dumps(metrics, ensure_ascii=False)}\n\n"
        f"Exhausted or low-yield keywords/categories to avoid or move beyond: {json.dumps(exhaustion, ensure_ascii=False)}\n\n"
        f"Do NOT propose these or close variants: {json.dumps(blocked, ensure_ascii=False)}"
    )
    current_app.logger.info("Discovery category discovery prompt: %s", prompt)
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You discover medical YouTube sub-specialties taught by individual credentialed clinicians. Return JSON only."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.45,
    )
    _store_discovery_icp_llm_usage(run_id=None, response=response, purpose="category_discovery")
    response_content = (response.choices[0].message.content or "").strip()
    current_app.logger.info("Discovery category discovery response: %s", response_content)
    payload = json.loads(response_content)
    write_conn = get_db()
    try:
        proposed: List[Dict[str, Any]] = []
        keyword_items: List[Dict[str, str]] = []
        for raw_category in (payload.get("categories") or [])[:2]:
            name = _normalize_discovery_category_name(raw_category.get("name"))
            parent_specialty = _normalize_discovery_category_name(raw_category.get("parent_specialty"))
            if not name or not parent_specialty:
                continue
            if _normalized_discovery_name(parent_specialty) not in {
                _normalized_discovery_name(item) for item in MEDICAL_DISCOVERY_SPECIALTIES
            }:
                current_app.logger.warning("Medical category rejected for unknown parent specialty: %s", raw_category)
                continue
            if _normalized_discovery_name(parent_specialty) not in _normalized_discovery_name(name):
                name = _normalize_discovery_category_name(f"{parent_specialty} — {name}")
            persona = " ".join(str(raw_category.get("persona") or "").strip().split())[:500]
            queries = _normalize_seed_search_keywords(raw_category.get("queries"), limit=3)[:3]
            candidate_items = [{"keyword": query, "category": name} for query in queries]
            candidate_items, rejected = _filter_medical_category_keyword_items(
                candidate_items, blocked_categories=blocked
            )
            if rejected or len(candidate_items) != 3:
                current_app.logger.warning("Medical category rejected because queries failed hard filter: %s", rejected)
                continue
            category_id = _get_or_create_discovery_category(write_conn, name, source="llm", status="testing", persona=persona)
            proposed.append(
                {
                    "id": category_id,
                    "name": name,
                    "parent_specialty": parent_specialty,
                    "persona": persona,
                    "rationale": str(raw_category.get("rationale") or "").strip()[:300],
                    "keywords": [item["keyword"] for item in candidate_items],
                }
            )
            keyword_items.extend(candidate_items)
        queue_counts = _insert_category_keyword_items_into_queue(
            write_conn,
            keyword_items,
            source="category_discovery",
            priority=0,
            due_now=True,
            blocked_categories=blocked,
        )
        write_conn.commit()
        return {
            "categories": proposed,
            "categories_proposed": [item["name"] for item in proposed],
            "categories_proposed_detail": [{"name": item["name"], "persona": item["persona"]} for item in proposed],
            "keywords": keyword_items,
            "newly_enqueued": int(queue_counts["newly_enqueued"]),
            "already_present": int(queue_counts["already_present"]),
            "errors": [],
        }
    except Exception:
        write_conn.rollback()
        raise
    finally:
        write_conn.close()


def retire_queued_keywords_for_dropped_categories(conn, category_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    if not table_columns(conn, "keyword_queue"):
        return []
    params: List[Any] = []
    category_filter = ""
    if category_ids:
        clean_ids = [int(category_id) for category_id in category_ids if category_id]
        if not clean_ids:
            return []
        category_filter = f"AND c.id IN ({','.join(['?'] * len(clean_ids))})"
        params.extend(clean_ids)
    rows = conn.execute(
        f"""
        SELECT q.id, q.keyword, c.name
        FROM keyword_queue q
        JOIN discovery_categories c ON c.id = q.category_id
        WHERE c.status = 'dropped'
          AND q.status = 'queued'
          {category_filter}
        ORDER BY c.id ASC, q.id ASC
        """,
        params,
    ).fetchall()
    if not rows:
        return []
    keyword_ids = [int(row[0]) for row in rows]
    placeholders = ",".join(["?"] * len(keyword_ids))
    conn.execute(
        f"""
        UPDATE keyword_queue
        SET status = 'retired',
            next_run_at = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE id IN ({placeholders})
        """,
        keyword_ids,
    )
    return [
        {"id": int(row[0]), "keyword": str(row[1] or ""), "category": str(row[2] or "")}
        for row in rows
    ]


def apply_discovery_category_daily_decisions(conn, *, include_saturation: bool = True) -> Dict[str, Any]:
    ensure_discovery_category_schema(conn)
    decisions: List[Dict[str, Any]] = []
    dropped_category_ids: List[int] = []
    testing_rows = conn.execute(
        """
        SELECT c.id, c.name, COALESCE(SUM(s.enriched), 0) AS enriched,
               COALESCE(SUM(s.icp_fit), 0) AS icp_fit
        FROM discovery_categories c
        LEFT JOIN discovery_run_keyword_stats s ON s.category_id = c.id
        WHERE c.status = 'testing'
        GROUP BY c.id, c.name
        """
    ).fetchall()
    for row in testing_rows:
        category_id = int(row[0])
        enriched = int(row[2] or 0)
        if enriched < 30:
            continue
        icp_fit = int(row[3] or 0)
        next_status = "kept" if icp_fit >= 2 else "dropped"
        conn.execute(
            "UPDATE discovery_categories SET status = ?, decided_at = CURRENT_TIMESTAMP WHERE id = ?",
            [next_status, category_id],
        )
        if next_status == "dropped":
            dropped_category_ids.append(category_id)
        decisions.append({"category": str(row[1] or ""), "status": next_status, "enriched": enriched, "icp_fit": icp_fit})
    retired_keywords = retire_queued_keywords_for_dropped_categories(conn, dropped_category_ids)
    if not include_saturation:
        return {"decisions": decisions, "retired_keywords": retired_keywords}
    active_rows = conn.execute(
        """
        SELECT id, name
        FROM discovery_categories
        WHERE status IN ('active', 'kept')
        ORDER BY id ASC
        """
    ).fetchall()
    for category_id, name in active_rows:
        recent = conn.execute(
            """
            SELECT raw_results, new_candidates
            FROM discovery_run_keyword_stats
            WHERE category_id = ?
            ORDER BY run_started_at DESC NULLS LAST, id DESC
            LIMIT 10
            """,
            [category_id],
        ).fetchall()
        if len(recent) < 10:
            continue
        raw_total = sum(int(row[0] or 0) for row in recent)
        new_total = sum(int(row[1] or 0) for row in recent)
        freshness = (new_total / raw_total) if raw_total else 0
        if freshness < 0.15:
            conn.execute(
                "UPDATE discovery_categories SET status = 'saturated', decided_at = CURRENT_TIMESTAMP WHERE id = ?",
                [category_id],
            )
            decisions.append({"category": str(name or ""), "status": "saturated", "freshness": round(freshness, 4)})
    return {"decisions": decisions, "retired_keywords": retired_keywords}


def _load_emailed_seed_channels(limit: int = LEAD_DISCOVERY_SEED_CHANNEL_LIMIT) -> List[Dict[str, Any]]:
    conn = get_db_readonly()
    try:
        has_scheduled = bool(table_columns(conn, "outreach_scheduled_emails"))
        sent_clause = "sl.emailed_at IS NOT NULL"
        join_scheduled = ""
        if has_scheduled:
            join_scheduled = "LEFT JOIN outreach_scheduled_emails ose ON ose.share_link_id = sl.id"
            sent_clause = "(sl.emailed_at IS NOT NULL OR ose.sent_at IS NOT NULL OR ose.status = 'sent')"
        rows = conn.execute(
            f"""
            SELECT
                l.youtube_channel_id,
                COALESCE(c.channel_name, l.creator_name, '') AS channel_name,
                COALESCE(v.title, '') AS first_video_title,
                MAX(COALESCE(sl.emailed_at, {'ose.sent_at' if has_scheduled else 'NULL'})) AS last_sent_at
            FROM autopilot_leads l
            JOIN short_share_links sl
              ON CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
            {join_scheduled}
            LEFT JOIN youtube_channels c
              ON c.channel_id = l.channel_id
            LEFT JOIN youtube_videos v
              ON v.id = l.first_video_id
            WHERE COALESCE(l.youtube_channel_id, '') <> ''
              AND COALESCE(sl.archived, false) = false
              AND {sent_clause}
            GROUP BY l.youtube_channel_id, COALESCE(c.channel_name, l.creator_name, ''), COALESCE(v.title, '')
            ORDER BY last_sent_at DESC NULLS LAST, l.youtube_channel_id
            LIMIT ?
            """,
            [max(1, min(int(limit or LEAD_DISCOVERY_SEED_CHANNEL_LIMIT), LEAD_DISCOVERY_SEED_CHANNEL_LIMIT))],
        ).fetchall()
    finally:
        conn.close()
    seeds: List[Dict[str, Any]] = []
    for row in rows:
        channel_id = str(row[0] or "").strip()
        if not channel_id:
            continue
        seeds.append(
            {
                "channel_id": channel_id,
                "channel_name": str(row[1] or "").strip(),
                "first_video_title": str(row[2] or "").strip(),
            }
        )
    return seeds


def _hydrate_seed_channel_context(seeds: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], int]:
    if not seeds:
        return [], 0
    read_calls = 0
    seed_by_id = {seed["channel_id"]: dict(seed) for seed in seeds if seed.get("channel_id")}
    channel_ids = list(seed_by_id.keys())
    for i in range(0, len(channel_ids), 50):
        chunk = channel_ids[i : i + 50]
        payload = _youtube_get_json(
            "channels",
            {"part": "snippet,contentDetails", "id": ",".join(chunk)},
            timeout=10,
        )
        read_calls += 1
        for item in payload.get("items") or []:
            channel_id = str(item.get("id") or "").strip()
            if channel_id not in seed_by_id:
                continue
            snippet = item.get("snippet") or {}
            content_details = item.get("contentDetails") or {}
            related = content_details.get("relatedPlaylists") or {}
            seed_by_id[channel_id]["channel_name"] = seed_by_id[channel_id].get("channel_name") or str(snippet.get("title") or "").strip()
            seed_by_id[channel_id]["channel_description"] = str(snippet.get("description") or "").strip()
            seed_by_id[channel_id]["uploads_playlist_id"] = str(related.get("uploads") or "").strip()

    hydrated: List[Dict[str, Any]] = []
    for seed in seed_by_id.values():
        uploads_playlist_id = str(seed.get("uploads_playlist_id") or "").strip()
        titles: List[str] = []
        if seed.get("first_video_title"):
            titles.append(str(seed["first_video_title"]).strip())
        if uploads_playlist_id:
            read_calls += 1
            batch = fetch_playlist_items_batch(
                playlist_id=uploads_playlist_id,
                max_results=LEAD_DISCOVERY_SEED_RECENT_TITLES,
            )
            for video in batch.get("videos") or []:
                title = str(video.get("title") or "").strip()
                if title and title not in titles:
                    titles.append(title)
                if len(titles) >= LEAD_DISCOVERY_SEED_RECENT_TITLES:
                    break
        seed["recent_titles"] = titles[:LEAD_DISCOVERY_SEED_RECENT_TITLES]
        hydrated.append(seed)
    return hydrated, read_calls


def _generate_keywords_from_seed_context(seeds: List[Dict[str, Any]]) -> List[str]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    compact_items = []
    for seed in seeds:
        compact_items.append(
            {
                "name": str(seed.get("channel_name") or "")[:120],
                "description": str(seed.get("channel_description") or "")[:700],
                "recent_titles": [str(title)[:140] for title in (seed.get("recent_titles") or [])[:LEAD_DISCOVERY_SEED_RECENT_TITLES]],
            }
        )
    prompt = (
        "These are my ideal target YouTube channels. Produce 15 distinct YouTube search "
        "keywords likely to surface similar channels I have not contacted. Return JSON only: "
        "{\"keywords\":[...]}.\n\n"
        + json.dumps(compact_items, ensure_ascii=False)
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You create concise YouTube lead-discovery search keywords from seed channels."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.35,
    )
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
        return _normalize_discovery_keywords(payload.get("keywords"))[:15]
    except Exception:
        return _normalize_discovery_keywords(content)[:15]


def _admin_json_auth_error():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return {"success": False, "errors": [{"error": "unauthorized", "message": "Admin session required."}]}, 401
    if (current_user.get("role") or "").strip().lower() != "admin":
        return {"success": False, "errors": [{"error": "forbidden", "message": "Admin access required."}]}, 403
    return None


def _lead_discovery_channel_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("http://") or text.startswith("https://"):
        return text
    if text.startswith("UC") and "/" not in text:
        return f"https://www.youtube.com/channel/{text}"
    return text


def _lead_discovery_existing_lead(conn, youtube_channel_id: str) -> Optional[Dict[str, Any]]:
    channel_id = str(youtube_channel_id or "").strip()
    if not channel_id:
        return None
    autopilot_columns = table_columns(conn, "autopilot_leads")
    if "youtube_channel_id" in autopilot_columns:
        row = conn.execute(
            """
            SELECT id
            FROM autopilot_leads
            WHERE youtube_channel_id = ?
            LIMIT 1
            """,
            [channel_id],
        ).fetchone()
        if row:
            return {"source": "autopilot_leads", "autopilot_lead_id": str(row[0] or "")}
    discovery_columns = table_columns(conn, "discovery_leads")
    if "youtube_channel_id" in discovery_columns and "autopilot_lead_id" in discovery_columns:
        row = conn.execute(
            """
            SELECT autopilot_lead_id
            FROM discovery_leads
            WHERE youtube_channel_id = ?
              AND autopilot_lead_id IS NOT NULL
            LIMIT 1
            """,
            [channel_id],
        ).fetchone()
        if row:
            return {"source": "discovery_leads", "autopilot_lead_id": str(row[0] or "")}
    return None


def _lead_discovery_dismissed(conn, youtube_channel_id: str) -> Optional[Dict[str, Any]]:
    channel_id = str(youtube_channel_id or "").strip()
    if not channel_id:
        return None
    discovery_columns = table_columns(conn, "discovery_leads")
    if "youtube_channel_id" not in discovery_columns or "status" not in discovery_columns:
        return None
    row = conn.execute(
        """
        SELECT id, status
        FROM discovery_leads
        WHERE youtube_channel_id = ?
          AND status = 'dismissed'
        LIMIT 1
        """,
        [channel_id],
    ).fetchone()
    if not row:
        return None
    return {"id": row[0], "status": str(row[1] or "dismissed")}


def _persist_already_lead_discovery_row(channel_id: str, matched_keyword: str, existing_lead: Dict[str, Any]) -> str:
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id:
        return "skipped"
    conn = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        if not columns:
            return "skipped"
        raw_json = json.dumps(
            {
                "channel_id": clean_channel_id,
                "channel_url": f"https://www.youtube.com/channel/{clean_channel_id}",
                "matched_keyword": matched_keyword,
                "status": "already_lead",
                "already_lead": existing_lead,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        conn.execute(
            f"""
            INSERT INTO discovery_leads (
                youtube_channel_id, channel_url, matched_keyword, status, raw_json,
                first_seen_at, last_seen_at, last_discovered_at
            )
            VALUES (?, ?, ?, 'already_lead', {_json_sql_param(conn)}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (youtube_channel_id) DO UPDATE SET
                channel_url = EXCLUDED.channel_url,
                matched_keyword = COALESCE(NULLIF(EXCLUDED.matched_keyword, ''), discovery_leads.matched_keyword),
                status = 'already_lead',
                raw_json = EXCLUDED.raw_json,
                last_seen_at = CURRENT_TIMESTAMP,
                last_discovered_at = CURRENT_TIMESTAMP
            """,
            [
                clean_channel_id,
                f"https://www.youtube.com/channel/{clean_channel_id}",
                str(matched_keyword or "").strip(),
                raw_json,
            ],
        )
        conn.commit()
        return "updated"
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Already-lead discovery persistence failed for channel=%s", clean_channel_id)
        return "failed"
    finally:
        if conn:
            conn.close()


def _json_sql_param(conn, placeholder: str = "?") -> str:
    if getattr(conn, "backend_name", "") == "postgres":
        return f"CAST({placeholder} AS JSONB)"
    return placeholder


def _lead_discovery_status(row: Dict[str, Any]) -> str:
    if _hard_numeric_disqualification_reason(row):
        return "disqualified"
    if row.get("icp_fit") is False:
        return "disqualified"
    if row.get("icp_fit") is True:
        if FACE_CHECK_ENFORCE and row.get("face_check_verdict") == "face_fail":
            return "disqualified"
        return "icp_qualified"
    return "discovered"


def _attach_lead_discovery_email(row: Dict[str, Any]) -> None:
    creator_email, email_source = _resolve_creator_email_with_source(
        row.get("channel_description"),
        row.get("_email_candidate_descriptions") or [],
    )
    row["creator_email"] = creator_email
    row["email_source"] = email_source


def _evaluate_discovery_candidate(
    row: Dict[str, Any],
    *,
    niche: str,
    ai_icp: bool,
    run_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Apply the same hard gate, ICP and face checks for discovery and re-evaluation."""
    hard_gate_reason = _hard_numeric_disqualification_reason(row)
    row["hard_gate_passed"] = hard_gate_reason is None
    row["hard_gate_reason"] = hard_gate_reason or ""
    if hard_gate_reason:
        row["icp_fit"] = False
        row["icp_reason"] = hard_gate_reason
    elif ai_icp:
        _attach_lead_discovery_email(row)
        row.update(_classify_lead_discovery_icp(niche, row, run_id=run_id))
        if row.get("icp_fit") is True:
            face_result = check_face_on_camera(row.get("face_check_video_samples") or [])
            face_response = face_result.pop("_face_check_response", None)
            face_model = face_result.pop("_face_check_model", None)
            row.update(face_result)
            if face_response is not None:
                _store_discovery_icp_llm_usage(
                    run_id=run_id,
                    response=face_response,
                    purpose="face_check",
                    model=face_model,
                )
            if FACE_CHECK_ENFORCE and row.get("face_check_verdict") == "face_fail":
                row["icp_reason"] = f"faceless: {row.get('face_check_presenter_type') or 'unknown'}"
    else:
        _attach_lead_discovery_email(row)
        row["icp_fit"] = None
        row["icp_reason"] = ""
    _apply_discovery_category_topic_gate(niche, row, run_id=run_id)
    return row


def _persist_discovery_lead(row: Dict[str, Any]) -> str:
    youtube_channel_id = str(row.get("channel_id") or "").strip()
    if not youtube_channel_id:
        return "skipped"
    conn = None
    greeting_lead_id = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        if not columns:
            return "skipped"
        status = _lead_discovery_status(row)
        raw_json = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        params = [
            youtube_channel_id,
            str(row.get("channel_url") or f"https://www.youtube.com/channel/{youtube_channel_id}"),
            row.get("channel_title"),
            row.get("channel_description"),
            row.get("subscriber_count"),
            row.get("longform_last_60d"),
            row.get("shorts_last_15d"),
            row.get("gate_subscriber"),
            row.get("gate_cadence"),
            row.get("eligible"),
            row.get("icp_fit"),
            row.get("icp_reason"),
            row.get("creator_name"),
            row.get("creator_email"),
            row.get("email_source"),
            row.get("email_confidence"),
            row.get("email_validation"),
            row.get("email_role"),
            row.get("is_generic_email"),
            row.get("website"),
            row.get("phone"),
            row.get("lead_tier"),
            row.get("email_source_url"),
            row.get("matched_keyword"),
            status,
            raw_json,
        ]
        insert_sql = f"""
            INSERT INTO discovery_leads (
                youtube_channel_id, channel_url, channel_title, channel_description,
                subscriber_count, longform_last_60d, shorts_last_15d,
                gate_subscriber, gate_cadence, eligible, icp_fit, icp_reason,
                creator_name, creator_email, email_source, email_confidence,
                email_validation, email_role, is_generic_email, website, phone,
                lead_tier, email_source_url, matched_keyword, status, raw_json,
                first_seen_at, last_seen_at, last_discovered_at
            )
            VALUES (
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?, {_json_sql_param(conn)},
                CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            )
            ON CONFLICT (youtube_channel_id) DO UPDATE SET
                channel_url = EXCLUDED.channel_url,
                channel_title = COALESCE(EXCLUDED.channel_title, discovery_leads.channel_title),
                channel_description = COALESCE(EXCLUDED.channel_description, discovery_leads.channel_description),
                subscriber_count = EXCLUDED.subscriber_count,
                longform_last_60d = EXCLUDED.longform_last_60d,
                shorts_last_15d = EXCLUDED.shorts_last_15d,
                gate_subscriber = EXCLUDED.gate_subscriber,
                gate_cadence = EXCLUDED.gate_cadence,
                eligible = EXCLUDED.eligible,
                icp_fit = EXCLUDED.icp_fit,
                icp_reason = COALESCE(EXCLUDED.icp_reason, discovery_leads.icp_reason),
                creator_name = COALESCE(EXCLUDED.creator_name, discovery_leads.creator_name),
                creator_email = COALESCE(NULLIF(EXCLUDED.creator_email, ''), discovery_leads.creator_email),
                email_source = COALESCE(NULLIF(EXCLUDED.email_source, ''), discovery_leads.email_source),
                email_confidence = COALESCE(EXCLUDED.email_confidence, discovery_leads.email_confidence),
                email_validation = COALESCE(NULLIF(EXCLUDED.email_validation, ''), discovery_leads.email_validation),
                email_role = COALESCE(NULLIF(EXCLUDED.email_role, ''), discovery_leads.email_role),
                is_generic_email = COALESCE(EXCLUDED.is_generic_email, discovery_leads.is_generic_email),
                website = COALESCE(NULLIF(EXCLUDED.website, ''), discovery_leads.website),
                phone = COALESCE(NULLIF(EXCLUDED.phone, ''), discovery_leads.phone),
                lead_tier = COALESCE(NULLIF(EXCLUDED.lead_tier, ''), discovery_leads.lead_tier),
                email_source_url = COALESCE(NULLIF(EXCLUDED.email_source_url, ''), discovery_leads.email_source_url),
                matched_keyword = COALESCE(NULLIF(EXCLUDED.matched_keyword, ''), discovery_leads.matched_keyword),
                status = CASE
                    WHEN discovery_leads.status IN ('dismissed', 'email_enriched', 'contacted', 'converted', 'archived') THEN discovery_leads.status
                    WHEN discovery_leads.status = 'icp_qualified' AND EXCLUDED.status = 'discovered' THEN discovery_leads.status
                    ELSE EXCLUDED.status
                END,
                raw_json = EXCLUDED.raw_json,
                last_seen_at = CURRENT_TIMESTAMP,
                last_discovered_at = CURRENT_TIMESTAMP
            RETURNING (xmax = 0) AS inserted
        """
        result = conn.execute(insert_sql, params)
        inserted_row = result.fetchone()
        optional_updates = []
        optional_params: List[Any] = []
        if "sweetspot_score" in columns:
            optional_updates.append("sweetspot_score = ?")
            optional_params.append(row.get("sweetspot_score"))
        if "best_source_video_id" in columns:
            optional_updates.append("best_source_video_id = ?")
            optional_params.append(row.get("best_source_video_id"))
        if "best_source_video_minutes" in columns:
            optional_updates.append("best_source_video_minutes = ?")
            optional_params.append(row.get("best_source_video_minutes"))
        if "is_clinician" in columns:
            optional_updates.append("is_clinician = ?")
            optional_params.append(bool(row.get("is_clinician")))
        if "already_posting_shorts" in columns:
            optional_updates.append("already_posting_shorts = ?")
            optional_params.append(bool(row.get("already_posting_shorts")))
        if "last_upload_at" in columns and row.get("last_upload_at"):
            optional_updates.append("last_upload_at = ?")
            optional_params.append(row.get("last_upload_at"))
        if "category" in columns:
            category = str(row.get("category") or row.get("niche") or "").strip()
            if row.get("category_topic_status"):
                optional_updates.append("category = ?")
            else:
                optional_updates.append("category = COALESCE(NULLIF(?, ''), category, '')")
            optional_params.append(category)
        for column in (
            "primary_focus",
            "category_topic_status",
            "category_topic_reason",
            "category_topic_tag",
        ):
            if column in columns and row.get(column) is not None:
                optional_updates.append(f"{column} = ?")
                optional_params.append(row.get(column))
        for column in (
            "content_category",
            "commercial_or_org",
            "commercial_or_org_reason",
            "content_category_classification_error",
        ):
            if column in columns and row.get(column) is not None:
                optional_updates.append(f"{column} = ?")
                optional_params.append(row.get(column))
        if "content_category_classified_at" in columns and row.get("content_category"):
            optional_updates.append("content_category_classified_at = CURRENT_TIMESTAMP")
        if "category_topic_checked_at" in columns and row.get("category_topic_status"):
            optional_updates.append("category_topic_checked_at = CURRENT_TIMESTAMP")
        if "is_blocklisted" in columns:
            category = str(row.get("category") or row.get("niche") or "").strip()
            optional_updates.append("is_blocklisted = ?")
            optional_params.append(
                discovery_text_is_blocked(
                    row.get("matched_keyword"),
                    row.get("content_category") or category,
                )
            )
        for column in (
            "face_check_verdict",
            "face_check_presenter_type",
            "face_check_same_person_count",
            "face_check_reason",
        ):
            if column in columns and row.get(column) is not None:
                optional_updates.append(f"{column} = ?")
                optional_params.append(row.get(column))
        if "face_checked_at" in columns and row.get("face_check_verdict"):
            optional_updates.append("face_checked_at = CURRENT_TIMESTAMP")
        if optional_updates:
            conn.execute(
                f"""
                UPDATE discovery_leads
                SET {", ".join(optional_updates)}
                WHERE youtube_channel_id = ?
                """,
                optional_params + [youtube_channel_id],
            )
        if status == "icp_qualified" and str(row.get("creator_email") or "").strip():
            lead_row = conn.execute(
                """
                SELECT id
                FROM discovery_leads
                WHERE youtube_channel_id = ?
                LIMIT 1
                """,
                [youtube_channel_id],
            ).fetchone()
            if lead_row:
                greeting_lead_id = lead_row[0]
        conn.commit()
        outcome = "inserted" if inserted_row and bool(inserted_row[0]) else "updated"
        conn.close()
        conn = None
        if greeting_lead_id:
            try:
                store_outreach_first_name_if_needed(greeting_lead_id, {"email": row.get("creator_email")})
            except Exception:
                current_app.logger.exception("Could not store outreach first name for discovery lead id=%s", greeting_lead_id)
        return outcome
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Lead discovery persistence failed for channel=%s", youtube_channel_id)
        return "failed"
    finally:
        if conn:
            conn.close()


def _utc_day_start_naive() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def _trakk_daily_usage(conn) -> Dict[str, Any]:
    from app.video_shorts.services.discovery_email_enrichment import (
        DEFAULT_CYCLE_TRAKK_CAP,
        configured_auto_batch_size,
        configured_daily_trakk_cap,
    )
    control_columns = table_columns(conn, "discovery_automation_control")
    lead_columns = table_columns(conn, "discovery_leads")
    enabled = False
    cap = configured_daily_trakk_cap()
    cycle_cap = configured_auto_batch_size(DEFAULT_CYCLE_TRAKK_CAP)
    if control_columns:
        cap_sql = "max_trakk_per_day" if "max_trakk_per_day" in control_columns else str(cap)
        cycle_cap_sql = "max_trakk_per_cycle" if "max_trakk_per_cycle" in control_columns else str(cycle_cap)
        row = conn.execute(
            f"""
            SELECT enabled, {cap_sql}, {cycle_cap_sql}
            FROM discovery_automation_control
            WHERE id = 1
            LIMIT 1
            """
        ).fetchone()
        enabled = bool(row and row[0])
        try:
            cap = configured_daily_trakk_cap(max(0, int(row[1] if row and row[1] is not None else cap)))
        except (TypeError, ValueError):
            cap = configured_daily_trakk_cap()
        try:
            cycle_cap = configured_auto_batch_size(max(0, int(row[2] if row and row[2] is not None else cycle_cap)))
        except (TypeError, ValueError):
            cycle_cap = configured_auto_batch_size(DEFAULT_CYCLE_TRAKK_CAP)
    used = 0
    if "enrichment_attempted_at" in lead_columns:
        backlog_exclusion = (
            "AND COALESCE(email_enrichment_lane, '') <> 'backlog'"
            if "email_enrichment_lane" in lead_columns
            else ""
        )
        used_row = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM discovery_leads
            WHERE enrichment_attempted_at >= ?
              AND COALESCE(email_source, '') IN ('', 'trakk')
              {backlog_exclusion}
            """,
            [_utc_day_start_naive()],
        ).fetchone()
        used = int((used_row[0] if used_row else 0) or 0)
    return {"enabled": enabled, "cap": cap, "cycle_cap": cycle_cap, "used": used, "remaining": max(0, cap - used)}


def _enqueue_auto_trakk_if_needed(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    candidate_count = sum(
        1
        for row in results
        if row.get("icp_fit") is True
        and not str(row.get("creator_email") or "").strip()
        and str(row.get("status") or "") != "already_lead"
        and not row.get("already_lead")
    )
    payload: Dict[str, Any] = {
        "enabled": False,
        "candidate_count": candidate_count,
        "used_today": 0,
        "daily_cap": 150,
        "cycle_cap": 38,
        "remaining_today": 0,
        "enqueued": False,
        "job_id": None,
        "batch_size": 0,
        "reason": "",
    }
    if candidate_count <= 0:
        payload["reason"] = "no_icp_qualified_no_email"
        return payload
    conn = None
    try:
        conn = get_db_readonly()
        usage = _trakk_daily_usage(conn)
    finally:
        if conn:
            conn.close()
    payload.update(
        {
            "enabled": bool(usage.get("enabled")),
            "used_today": int(usage.get("used") or 0),
            "daily_cap": int(usage.get("cap") or 0),
            "cycle_cap": int(usage.get("cycle_cap") or 0),
            "remaining_today": int(usage.get("remaining") or 0),
        }
    )
    if not payload["enabled"]:
        payload["reason"] = "automation_disabled"
        return payload
    if payload["remaining_today"] <= 0:
        payload["reason"] = "trakk_daily_cap_reached"
        current_app.logger.info("trakk_daily_cap_reached used=%s cap=%s", payload["used_today"], payload["daily_cap"])
        return payload
    if payload["cycle_cap"] <= 0:
        payload["reason"] = "trakk_cycle_cap_zero"
        return payload
    batch_size = min(candidate_count, payload["remaining_today"], payload["cycle_cap"])
    enqueue_result = enqueue_worker_job(
        user_id="system",
        job_type=JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
        payload={
            "batch_size": batch_size,
            "auto": True,
            "daily_cap": payload["daily_cap"],
            "job_origin": DISCOVERY_JOB_ORIGIN,
        },
        input_hash=f"discovery-auto-email-enrich:{uuid4()}",
        max_attempts=3,
        priority=25,
    )
    job = enqueue_result.get("job") or {}
    payload.update({"enqueued": True, "job_id": job.get("id"), "batch_size": batch_size, "reason": "enqueued"})
    return payload


def _load_emailed_seed_sources(conn) -> List[Dict[str, Any]]:
    has_scheduled = bool(table_columns(conn, "outreach_scheduled_emails"))
    scheduled_union = ""
    if has_scheduled:
        scheduled_union = """
            UNION ALL
            SELECT DISTINCT
                COALESCE(NULLIF(l.youtube_channel_id, ''), c.youtube_channel_id) AS youtube_channel_id,
                c.channel_id AS local_channel_id,
                COALESCE(c.channel_name, l.creator_name, '') AS channel_name,
                COALESCE(c.channel_description, '') AS channel_description,
                v.video_id AS source_video_id,
                COALESCE(v.title, '') AS source_video_title,
                ose.sent_at AS sent_at
            FROM autopilot_leads l
            JOIN short_share_links sl
              ON CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
            JOIN outreach_scheduled_emails ose
              ON ose.share_link_id = sl.id
            LEFT JOIN youtube_channels c ON c.channel_id = l.channel_id
            LEFT JOIN youtube_videos v ON v.id = l.first_video_id
            WHERE (ose.sent_at IS NOT NULL OR ose.status = 'sent')
              AND COALESCE(sl.archived, false) = false
              AND COALESCE(COALESCE(NULLIF(l.youtube_channel_id, ''), c.youtube_channel_id), '') <> ''
        """
    rows = conn.execute(
        f"""
        WITH emailed AS (
            SELECT DISTINCT
                COALESCE(NULLIF(l.youtube_channel_id, ''), c.youtube_channel_id) AS youtube_channel_id,
                c.channel_id AS local_channel_id,
                COALESCE(c.channel_name, l.creator_name, '') AS channel_name,
                COALESCE(c.channel_description, '') AS channel_description,
                v.video_id AS source_video_id,
                COALESCE(v.title, '') AS source_video_title,
                sl.emailed_at AS sent_at
            FROM autopilot_leads l
            JOIN short_share_links sl
              ON CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
            LEFT JOIN youtube_channels c ON c.channel_id = l.channel_id
            LEFT JOIN youtube_videos v ON v.id = l.first_video_id
            WHERE sl.emailed_at IS NOT NULL
              AND COALESCE(sl.archived, false) = false
              AND COALESCE(COALESCE(NULLIF(l.youtube_channel_id, ''), c.youtube_channel_id), '') <> ''
            {scheduled_union}
        ), ranked AS (
            SELECT
                youtube_channel_id,
                local_channel_id,
                channel_name,
                channel_description,
                source_video_id,
                source_video_title,
                sent_at,
                ROW_NUMBER() OVER (
                    PARTITION BY youtube_channel_id
                    ORDER BY sent_at DESC NULLS LAST, source_video_id
                ) AS rn
            FROM emailed
        )
        SELECT
            r.youtube_channel_id,
            r.local_channel_id,
            r.channel_name,
            r.channel_description,
            r.source_video_id,
            r.source_video_title,
            COALESCE(t.full_text, '') AS transcript_text
        FROM ranked r
        LEFT JOIN youtube_transcripts t ON t.video_id = r.source_video_id
        WHERE r.rn = 1
        ORDER BY r.sent_at DESC NULLS LAST, r.youtube_channel_id
        """,
    ).fetchall()
    seeds: List[Dict[str, Any]] = []
    for row in rows:
        channel_id = str(row[0] or "").strip()
        if not channel_id:
            continue
        seeds.append(
            {
                "channel_id": channel_id,
                "local_channel_id": row[1],
                "channel_name": str(row[2] or "").strip(),
                "channel_description": str(row[3] or "").strip(),
                "source_video_id": str(row[4] or "").strip(),
                "source_video_title": str(row[5] or "").strip(),
                "transcript_text": str(row[6] or "").strip(),
            }
        )
    return seeds


def _summarize_seed_transcript(seed: Dict[str, Any]) -> str:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    transcript = " ".join(str(seed.get("transcript_text") or "").split())
    if not transcript:
        return ""
    prompt = (
        "Summarize this YouTube seed channel transcript in 3-5 sentences for learning an ICP lookalike profile. "
        "Focus on the creator's persona, audience, teaching style, expertise, monetizable offer signals, and recurring topics. "
        "Return plain text only.\n\n"
        f"Channel: {seed.get('channel_name') or seed.get('channel_id')}\n"
        f"Channel description: {str(seed.get('channel_description') or '')[:1200]}\n\n"
        f"Transcript:\n{transcript[:18000]}"
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You summarize creator transcripts for B2B lead-discovery ICP learning."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    return " ".join((response.choices[0].message.content or "").strip().split())[:3000]


def _generate_seed_icp_profile(profile_items: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    compact_items = [
        {
            "channel_name": str(item.get("channel_name") or "")[:160],
            "channel_description": str(item.get("channel_description") or "")[:900],
            "transcript_summary": str(item.get("transcript_summary") or "")[:1600],
        }
        for item in profile_items
    ]
    prompt = (
        "These are channels we already emailed and consider strong lookalike seeds. "
        "Learn the shared ICP profile, then produce YouTube search keywords likely to find similar creators. "
        "Return STRICT JSON only: {\"profile_text\":\"concise profile\", \"keywords\":[\"keyword\", ...]}.\n\n"
        "The target is broad: solo educators, coaches, consultants, and expert creators who talk to camera, "
        "make long-form educational content, and likely have something to sell. Do not narrow to therapists only.\n\n"
        + json.dumps(compact_items, ensure_ascii=False)
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You learn concise ICP profiles and YouTube discovery keywords from seed creator channels."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.25,
    )
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
    except Exception:
        payload = {"profile_text": content[:2500], "keywords": _normalize_discovery_keywords(content)}
    return {
        "profile_text": str(payload.get("profile_text") or "").strip()[:5000],
        "keywords": _normalize_discovery_keywords(payload.get("keywords"))[:15],
    }


def _normalize_seed_search_keywords(raw_keywords: Any, *, limit: int = 20) -> List[str]:
    if isinstance(raw_keywords, list):
        values = raw_keywords
    else:
        values = re.split(r"[\n,;]+", str(raw_keywords or ""))
    keywords: List[str] = []
    seen = set()
    blocked = ("solo educator", "online coach", "consultant", "youtube channel", "expert creator")
    for value in values:
        keyword = " ".join(str(value or "").strip().strip('"').split())
        if not keyword:
            continue
        lowered = keyword.lower()
        if lowered in seen or any(term == lowered for term in blocked) or discovery_text_is_blocked(keyword):
            continue
        seen.add(lowered)
        keywords.append(keyword[:120])
        if len(keywords) >= limit:
            break
    return keywords


def _generate_seed_search_keyword_items(
    profile_items: List[Dict[str, Any]],
    existing_keywords: Optional[List[str]] = None,
    *,
    discovery_context: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, str]]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    compact_items = [
        {
            "channel_name": str(item.get("channel_name") or "")[:160],
            "source_video_title": str(item.get("source_video_title") or "")[:180],
            "transcript_summary": str(item.get("transcript_summary") or "")[:1200],
        }
        for item in profile_items
    ]
    exclusion_keywords = _normalize_seed_search_keywords(existing_keywords or [], limit=220)
    exclusion_text = ""
    if exclusion_keywords:
        exclusion_text = (
            "\n\nDo NOT produce these existing keywords or close variants/synonyms of them:\n"
            + json.dumps(exclusion_keywords[:200], ensure_ascii=False)
        )
    category_text = ""
    blocked_text = ""
    exhaustion_text = ""
    if discovery_context is not None:
        try:
            metrics = list(discovery_context.get("metrics") or [])
            blocked = list(discovery_context.get("blocked") or [])
            exhaustion = dict(discovery_context.get("exhaustion") or {})
            category_text = (
                "\n\nGenerate for active/kept categories only. Favor categories with high icp_email_found AND stable/high freshness. "
                "Do not keep choosing a category whose freshness is low or falling; if a proven category is getting saturated, "
                "go more specific into fresh long-tail subtopics instead of repeating the same head topic. "
                "Balance genuinely new category exploration with deeper fresh subtopic discovery inside proven categories. "
                "Return each keyword with the category name you used.\n"
                f"Active/kept/testing category metrics: {json.dumps(metrics, ensure_ascii=False)}"
            )
            blocked_text = f"\n\nNever generate for these dropped/saturated categories or close variants: {json.dumps(blocked, ensure_ascii=False)}"
            exhaustion_text = (
                "\n\nAvoid these exhausted or low-yield keywords/categories and close variants. They recently produced zero new leads "
                "or freshness below 40%; do not paraphrase them. If you use a related category, move into a narrower unexplored angle:\n"
                + json.dumps(exhaustion, ensure_ascii=False)
            )
        except Exception:
            _log_discovery_exception("Could not load discovery category metrics for seed keyword generation")
    hard_blocklist = discovery_blocklist_prompt_text()
    prompt = (
        "These are real creator channels we target. Produce 20 YouTube search queries that find MORE individual creators who "
        "talk to camera under their own name. Target doctors, physical therapists, therapists/LCSWs, coaches, and people telling "
        "their own midlife or retirement-life stories. Exclude firms, clinics, hospitals, companies, multi-person brands, and "
        "faceless channels. Every query must look like something a VIEWER would actually type into YouTube search, such as "
        "'empty nest syndrome', 'perimenopause anxiety at night', 'retiring at 60 regrets', or 'low testosterone symptoms men'. "
        "Each query must be 2-6 words. Profession-led wording such as 'doctor explains', 'neurologist', or 'physical therapist' "
        "may appear in at most 6 of the 20 queries (30%); most queries must contain no profession. Never use the verbs "
        "'discusses', 'shares', or 'talks about', and never use the pattern 'coach on ...' or 'therapist on ...'. "
        "Do not use rare disease names, procedure jargon, or long title-style phrases. "
        "Strongly favor doctors, physical therapists, therapists, menopause, men's health, neurology, midlife/retirement lifestyle "
        "stories, and broadly useful coaching. Keep financial advisors at normal weight. Reduce crafts/textile/DIY, narrow medical "
        "subspecialties, and business/marketing coaching. Cover health specialties, menopause, men's health, mental health, "
        f"Never propose hobby/craft/DIY categories. Hard blocklist (keyword and category): {hard_blocklist}. "
        "midlife/retirement life, and coaching in every response. NON-NEGOTIABLE OUTPUT CONTRACT: return exactly 20 objects with "
        "20 DISTINCT category values—never use the same category twice in one response. Use stable, specific category names from "
        "the supplied metrics/reference; do not invent synonym category names to evade this rule. One category per response means "
        "the three daily lanes cannot exceed three keywords per category. A response containing a duplicate category is invalid. "
        "Never repeat an existing keyword or produce a meaning-level near-duplicate: treat synonyms, reordered words, singular/plural "
        "changes, and lightly rephrased search intent as duplicates, not merely exact-string matches. "
        "Return STRICT JSON only: {\"keywords\":[{\"keyword\":\"query\", \"category\":\"category name\"}, ...]}.\n\n"
        "Useful health category reference (not an exhaustive category restriction):\n"
        + json.dumps(MEDICAL_DISCOVERY_SPECIALTIES, ensure_ascii=False)
        + "\n\n"
        "Seed channel signals:\n"
        + json.dumps(compact_items, ensure_ascii=False)
        + category_text
        + blocked_text
        + exhaustion_text
        + exclusion_text
    )
    current_app.logger.info("Discovery keyword generator prompt: %s", prompt)
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": (
                    "You create realistic viewer-typed YouTube searches for individual creator outreach. Return exactly 20 JSON "
                    "items with 20 distinct category values. Never repeat a category, never use templated presenter phrasing, and "
                    "follow every lexical and duplicate constraint in the user prompt."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.35,
    )
    _store_discovery_icp_llm_usage(run_id=None, response=response, purpose="keyword_generator")
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
        return _normalize_category_keyword_items(payload.get("keywords"), limit=20)
    except Exception:
        return _normalize_category_keyword_items(content, limit=20)


def _generate_icp_definition_keyword_items(discovery_context: Dict[str, Any], *, lane: str = "icp_exploration") -> List[Dict[str, str]]:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    metrics = list(discovery_context.get("metrics") or [])
    blocked = list(discovery_context.get("blocked") or [])
    exhaustion = dict(discovery_context.get("exhaustion") or {})
    existing_queue_categories = list(discovery_context.get("existing_queue_categories") or [])
    lane_name = "good-category deepening" if lane == "category_deepening" else "seed-independent ICP exploration"
    lane_instruction = (
        "Generate NEW keyword intents INSIDE existing categories. Use the exact category names supplied in the active-category "
        "metrics; never invent, rename, narrow, or paraphrase a category. Reusing a category across multiple proposals is allowed. "
        "Focus on non-falling freshness and real ICP+email output, but go narrower into unexplored long-tail viewer problems. "
        "Do not repeat a category's broad head terms. Prioritize these category groups in order: "
        f"{json.dumps(DISCOVERY_DEEPENING_PRIORITY_GROUPS, ensure_ascii=False)}."
        if lane == "category_deepening"
        else "Propose NEW creator verticals whose category does not already occur in the keyword queue. Explore different "
        "consumer-facing subject areas, not narrower versions, aliases, or lookalikes of an existing queue category."
    )
    focus_instruction = (
        "Favor genuinely new individual-expert verticals such as pharmacy education, speech-language therapy, veterinary advice, "
        "audiology, chiropractic education, and nurse-practitioner education, but only when that vertical is absent from the "
        "forbidden queue-category list. Spread across distinct professions and viewer problems."
        if lane == "icp_exploration"
        else "Favor proven health, midlife/retirement, mental-health, and broadly useful coaching categories while moving into "
        "fresh long-tail viewer problems."
    )
    hard_blocklist = discovery_blocklist_prompt_text()
    prompt = (
        f"You are generating YouTube discovery keywords for Minti's {lane_name} lane. "
        "Do NOT use seed channel examples. Use only the ICP definition and performance signals below.\n\n"
        "ICP definition: an individual creator who talks to camera in long-form YouTube videos under their own name. Target "
        "individual credentialed experts and creators such as dentists, pharmacists, speech therapists, veterinarians, "
        "audiologists, chiropractors, nurse practitioners, doctors, physical therapists, therapists/LCSWs, coaches, and people "
        "telling their own midlife or retirement-life stories. "
        "Exclude firms, clinics, hospitals, companies, multi-person brands, and faceless channels.\n\n"
        f"{lane_instruction}\n"
        "Return 20 YouTube search queries that look like something a VIEWER would actually type, such as 'empty nest syndrome', "
        "'perimenopause anxiety at night', 'retiring at 60 regrets', or 'low testosterone symptoms men'. Each query must be 2-6 "
        "words. Profession-led wording such as 'doctor explains', 'neurologist', or 'physical therapist' may appear in at most "
        "6 of the 20 queries (30%); most queries must contain no profession. Never use the verbs 'discusses', 'shares', or "
        "'talks about', and never use the pattern 'coach on ...' or 'therapist on ...'. Do not use rare disease names, procedure "
        "jargon, or long title-style phrases. "
        f"{focus_instruction} Never propose hobby/craft/DIY categories. Hard blocklist (keyword and category): {hard_blocklist}. "
        "Also reduce business/marketing coaching. "
        + (
            "Every category must exactly match an existing active/kept/testing category in the metrics below. Duplicate category "
            "values are allowed; keyword intents must be distinct. "
            if lane == "category_deepening"
            else "Every category must be a genuinely NEW creator vertical absent from the forbidden queue-category list below; "
            "do not rename, narrow, or paraphrase an existing category. Return 20 DISTINCT category values; a response containing "
            "a duplicate category is invalid. "
        )
        + "NON-NEGOTIABLE OUTPUT CONTRACT: return exactly 20 objects. Use stable, specific category names from the supplied "
        "metrics/reference; do not invent synonym category names to evade this rule. "
        "Avoid popular/generic head terms and meaning-level near-duplicates of exhausted or prior keywords; synonyms, word-order "
        "changes, singular/plural changes, and lightly rephrased search intent still count as duplicates. Return STRICT JSON only: "
        "{\"keywords\":[{\"keyword\":\"query\", \"category\":\"category name\"}, ...]}.\n\n"
        f"Useful health category reference (not an exhaustive category restriction): {json.dumps(MEDICAL_DISCOVERY_SPECIALTIES, ensure_ascii=False)}\n\n"
        f"Active/kept/testing category metrics: {json.dumps(metrics, ensure_ascii=False)}\n\n"
        f"Dropped/saturated categories to avoid: {json.dumps(blocked, ensure_ascii=False)}\n\n"
        f"Existing keyword-queue categories (FORBIDDEN, including aliases and narrower variants): {json.dumps(existing_queue_categories, ensure_ascii=False)}\n\n"
        f"Exhausted or low-yield keywords/categories to avoid or move beyond: {json.dumps(exhaustion, ensure_ascii=False)}"
    )
    current_app.logger.info("Discovery %s keyword generator prompt: %s", lane, prompt)
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": (
                    "You create realistic viewer-typed YouTube searches for individual creator outreach. Return exactly 20 JSON "
                    "items and follow the lane-specific category, lexical, and duplicate constraints in the user prompt. Return JSON only."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0.45 if lane == "icp_exploration" else 0.35,
    )
    _store_discovery_icp_llm_usage(run_id=None, response=response, purpose=lane)
    content = (response.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
        return _parse_category_keyword_proposals(payload.get("keywords"), limit=20)
    except Exception:
        return _parse_category_keyword_proposals(content, limit=20)


def _generate_seed_search_keywords(profile_items: List[Dict[str, Any]], existing_keywords: Optional[List[str]] = None) -> List[str]:
    return [item["keyword"] for item in _generate_seed_search_keyword_items(profile_items, existing_keywords=existing_keywords)]


def _filter_seed_keywords_against_profile(keywords: List[str], profile_text: str) -> Dict[str, List[str]]:
    normalized = _normalize_seed_search_keywords(keywords, limit=20)
    profile = " ".join(str(profile_text or "").split())
    if not normalized or not profile:
        return {"kept": normalized, "dropped": []}
    if not _openai_client:
        return {"kept": normalized, "dropped": []}
    prompt = (
        "Filter these YouTube search keywords for the creator discovery ICP. Keep queries that could find an individual creator "
        "talking to camera under their own name: dentists, pharmacists, speech therapists, veterinarians, audiologists, "
        "chiropractors, nurse practitioners, doctors, physical therapists, therapists/LCSWs, coaches, financial advisors, or "
        "people telling their own midlife or retirement-life stories. Drop firms, clinics, hospitals, companies, multi-person brands, "
        "faceless channels, crafts/textile/DIY, narrow procedure jargon, and business/marketing coaching. Keep every realistic viewer "
        "search that maps to the ICP; do not drop it merely because it contains no profession, uses plain viewer language, or is a "
        "broad life problem within the target categories. A profession word is not required for ICP fit. Drop wording with the verbs "
        "'discusses', 'shares', or 'talks about', and drop 'coach on ...'/'therapist on ...' patterns. In the kept list, profession-led "
        "queries must be no more than 30%. Also drop semantic near-duplicates, including synonyms, reordered words, singular/plural "
        "changes, and lightly rephrased versions of the same search intent. Return as many valid keywords as possible. "
        "Return STRICT JSON only: {\"kept\":[\"keyword\"],\"dropped\":[\"keyword\"]}.\n\n"
        f"ICP profile:\n{profile[:2500]}\n\n"
        f"Keywords:\n{json.dumps(normalized, ensure_ascii=False)}"
    )
    try:
        response = _openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": "You conservatively filter YouTube discovery keywords for ICP fit."},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        content = (response.choices[0].message.content or "").strip()
        payload = json.loads(content)
        kept = _normalize_seed_search_keywords(payload.get("kept"), limit=20)
        dropped = _normalize_seed_search_keywords(payload.get("dropped"), limit=20)
    except Exception:
        current_app.logger.exception("Seed keyword ICP filter failed; keeping generated keywords")
        return {"kept": normalized, "dropped": []}
    normalized_by_lower = {keyword.lower(): keyword for keyword in normalized}
    kept_lowers = {keyword.lower() for keyword in kept}
    dropped_lowers = {keyword.lower() for keyword in dropped}
    final_kept = [keyword for keyword in normalized if keyword.lower() in kept_lowers and keyword.lower() not in dropped_lowers]
    final_dropped = [normalized_by_lower[value] for value in dropped_lowers if value in normalized_by_lower and value not in {k.lower() for k in final_kept}]
    if not final_kept:
        current_app.logger.warning("Seed keyword ICP filter returned no kept keywords; preserving generated keywords")
        return {"kept": normalized, "dropped": []}
    if final_dropped:
        current_app.logger.info("Seed keyword ICP filter dropped keywords: %s", final_dropped)
    return {"kept": final_kept, "dropped": final_dropped}


def _filter_generated_keyword_items(
    items: List[Dict[str, str]],
    *,
    blocked_keywords: List[str],
    profile_text: str,
    limit: int,
    blocked_categories: Optional[List[str]] = None,
    apply_profile_filter: bool = True,
) -> Dict[str, Any]:
    normalized_items = _normalize_category_keyword_items(items, limit=max(len(items), 1))
    normalized_items, medical_rejected = _filter_medical_category_keyword_items(
        normalized_items, blocked_categories=blocked_categories
    )
    filtered_items, variant_dropped_keywords = _filter_close_discovery_keyword_variants(normalized_items, blocked_keywords)
    generated_keywords = [item["keyword"] for item in filtered_items]
    filter_result = (
        _filter_seed_keywords_against_profile(generated_keywords, profile_text)
        if apply_profile_filter
        else {"kept": generated_keywords, "dropped": []}
    )
    keywords = filter_result["kept"][: max(0, int(limit))]
    item_by_keyword = {item["keyword"].lower(): item for item in filtered_items}
    kept_items = [
        {
            "keyword": keyword,
            "category": item_by_keyword.get(keyword.lower(), {}).get("category", ""),
        }
        for keyword in keywords
    ]
    rejection_reasons: Dict[str, str] = {}
    rejection_reasons.update(
        {str(item.get("keyword") or "").strip().lower(): "blocked_or_off_focus" for item in medical_rejected}
    )
    rejection_reasons.update(
        {str(keyword).strip().lower(): "semantic_near_duplicate" for keyword in variant_dropped_keywords}
    )
    rejection_reasons.update(
        {str(keyword).strip().lower(): "icp_profile_filter" for keyword in filter_result["dropped"]}
    )
    return {
        "items": kept_items,
        "keywords": keywords,
        "dropped_keywords": [item["keyword"] for item in medical_rejected] + list(variant_dropped_keywords) + filter_result["dropped"],
        "generated_raw": len(normalized_items),
        "rejection_reasons": rejection_reasons,
    }


def _fetch_recent_channel_titles(channel_id: str, *, limit: int = LEAD_DISCOVERY_SEED_RECENT_TITLES) -> List[str]:
    clean_channel_id = str(channel_id or "").strip()
    if not clean_channel_id:
        return []
    try:
        channel_meta = get_channel_metadata(f"https://www.youtube.com/channel/{clean_channel_id}")
        uploads_playlist_id = str(channel_meta.get("uploads_playlist_id") or "").strip()
        if not uploads_playlist_id:
            return []
        batch = fetch_playlist_items_batch(
            playlist_id=uploads_playlist_id,
            max_results=max(1, min(int(limit or LEAD_DISCOVERY_SEED_RECENT_TITLES), LEAD_DISCOVERY_SEED_RECENT_TITLES)),
        )
    except Exception:
        current_app.logger.exception("Could not fetch recent titles for promoted discovery seed channel=%s", clean_channel_id)
        return []
    titles: List[str] = []
    for video in batch.get("videos") or []:
        title = " ".join(str(video.get("title") or "").strip().split())
        if title and title not in titles:
            titles.append(title[:180])
    return titles[:LEAD_DISCOVERY_SEED_RECENT_TITLES]


def _summarize_promoted_discovery_seed(lead: Dict[str, Any], recent_titles: List[str]) -> str:
    if not _openai_client:
        raise RuntimeError("OPENAI_API_KEY missing")
    prompt = (
        "Create a 3-5 sentence synthetic seed summary for this promoted YouTube discovery lead. "
        "There is no transcript, so infer only from the channel title, channel description, and recent video titles. "
        "Focus on creator persona, audience, teaching style, expertise, offer signals, and recurring topics. "
        "Return plain text only.\n\n"
        f"Channel: {lead.get('channel_title') or lead.get('youtube_channel_id')}\n"
        f"Channel description: {str(lead.get('channel_description') or '')[:1600]}\n"
        f"Recent titles: {json.dumps(recent_titles[:LEAD_DISCOVERY_SEED_RECENT_TITLES], ensure_ascii=False)}"
    )
    response = _openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": "You summarize promoted creator-channel leads for seed-based ICP keyword discovery."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.2,
    )
    summary = " ".join((response.choices[0].message.content or "").strip().split())[:2800]
    return f"{SYNTHETIC_SEED_PREFIX} {summary}".strip()


def _promote_discovery_lead_to_seed(conn, lead: Dict[str, Any], *, seed_notes: str = "manual seed promotion") -> Dict[str, Any]:
    lead_id = int(lead.get("id") or 0)
    channel_id = str(lead.get("youtube_channel_id") or "").strip()
    creator_email = str(lead.get("creator_email") or "").strip()
    status = str(lead.get("status") or "").strip()
    if not creator_email:
        return {"promoted": False, "summary_created": False, "reason": "missing_email"}
    if status != "email_enriched":
        return {"promoted": False, "summary_created": False, "reason": "status_not_email_enriched"}
    if not channel_id:
        return {"promoted": False, "summary_created": False, "reason": "missing_channel_id"}

    existing_seed = conn.execute(
        """
        SELECT source_video_id, transcript_summary
        FROM seed_channel_profiles
        WHERE channel_id = ?
        LIMIT 1
        """,
        [channel_id],
    ).fetchone()
    existing_summary = str((existing_seed or [None, ""])[1] or "").strip()
    should_create_summary = not existing_summary or existing_summary.startswith(SYNTHETIC_SEED_PREFIX)
    summary_created = False
    if should_create_summary:
        recent_titles = _fetch_recent_channel_titles(channel_id)
        summary = _summarize_promoted_discovery_seed(lead, recent_titles)
        summary_created = True
        if existing_seed:
            conn.execute(
                """
                UPDATE seed_channel_profiles
                SET source_video_id = NULL,
                    transcript_summary = ?
                WHERE channel_id = ?
                """,
                [summary, channel_id],
            )
        else:
            conn.execute(
                """
                INSERT INTO seed_channel_profiles (
                    channel_id, source_video_id, transcript_summary, created_at
                )
                VALUES (?, NULL, ?, CURRENT_TIMESTAMP)
                """,
                [channel_id, summary],
            )
    conn.execute(
        """
        UPDATE discovery_leads
        SET is_seed = true,
            promoted_at = COALESCE(promoted_at, CURRENT_TIMESTAMP),
            seed_notes = COALESCE(seed_notes, ?)
        WHERE id = ?
        """,
        [seed_notes, lead_id],
    )
    return {"promoted": True, "summary_created": summary_created, "reason": ""}


def load_seed_pool(conn=None) -> List[Dict[str, Any]]:
    owns_conn = conn is None
    if owns_conn:
        conn = get_db_readonly()
    try:
        seed_rows = conn.execute(
            """
            SELECT
                scp.channel_id,
                scp.source_video_id,
                scp.transcript_summary,
                COALESCE(
                    dl.channel_title,
                    (
                        SELECT yc.channel_name
                        FROM youtube_channels yc
                        WHERE yc.youtube_channel_id = scp.channel_id
                          AND COALESCE(yc.channel_name, '') <> ''
                        ORDER BY yc.channel_id DESC
                        LIMIT 1
                    ),
                    scp.channel_id
                ) AS channel_name,
                COALESCE(
                    dl.channel_description,
                    (
                        SELECT yc.channel_description
                        FROM youtube_channels yc
                        WHERE yc.youtube_channel_id = scp.channel_id
                          AND COALESCE(yc.channel_description, '') <> ''
                        ORDER BY yc.channel_id DESC
                        LIMIT 1
                    ),
                    ''
                ) AS channel_description,
                COALESCE(yv.title, '') AS source_video_title,
                CASE WHEN scp.transcript_summary LIKE ? THEN 'synthetic' ELSE 'transcript' END AS seed_kind
            FROM seed_channel_profiles scp
            LEFT JOIN discovery_leads dl ON dl.youtube_channel_id = scp.channel_id
            LEFT JOIN youtube_videos yv ON yv.video_id = scp.source_video_id
            ORDER BY scp.created_at DESC NULLS LAST, scp.channel_id
            """,
            [f"{SYNTHETIC_SEED_PREFIX}%"],
        ).fetchall()
        pool: List[Dict[str, Any]] = []
        seen = set()
        for row in seed_rows:
            channel_id = str(row[0] or "").strip()
            summary = str(row[2] or "").strip()
            if not channel_id or not summary:
                continue
            seen.add(channel_id)
            pool.append(
                {
                    "channel_id": channel_id,
                    "source_video_id": str(row[1] or "").strip(),
                    "transcript_summary": summary,
                    "channel_name": str(row[3] or channel_id).strip(),
                    "channel_description": str(row[4] or "").strip(),
                    "source_video_title": str(row[5] or "").strip(),
                    "seed_kind": str(row[6] or "transcript"),
                }
            )

        if "is_seed" in table_columns(conn, "discovery_leads"):
            promoted_rows = conn.execute(
                """
                SELECT youtube_channel_id, channel_title, channel_description
                FROM discovery_leads
                WHERE COALESCE(is_seed, false) IS TRUE
                ORDER BY promoted_at DESC NULLS LAST, id DESC
                """
            ).fetchall()
            for row in promoted_rows:
                channel_id = str(row[0] or "").strip()
                if not channel_id or channel_id in seen:
                    continue
                pool.append(
                    {
                        "channel_id": channel_id,
                        "source_video_id": "",
                        "transcript_summary": f"{SYNTHETIC_SEED_PREFIX} {str(row[2] or '').strip()}"[:3000],
                        "channel_name": str(row[1] or channel_id).strip(),
                        "channel_description": str(row[2] or "").strip(),
                        "source_video_title": "",
                        "seed_kind": "synthetic",
                    }
                )
        return pool
    finally:
        if owns_conn and conn:
            conn.close()


def _insert_keywords_into_queue(conn, keywords: List[Any], *, source: str = "seed") -> Dict[str, Any]:
    items = _normalize_category_keyword_items(keywords, limit=max(len(keywords), 1))
    return _insert_category_keyword_items_into_queue(conn, items, source=source, priority=100, due_now=False)


def _existing_discovery_channel_ids(conn, channel_ids: List[str]) -> set[str]:
    clean_ids = []
    seen = set()
    for channel_id in channel_ids:
        clean = str(channel_id or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            clean_ids.append(clean)
    if not clean_ids or not table_columns(conn, "discovery_leads"):
        return set()
    existing: set[str] = set()
    for index in range(0, len(clean_ids), 200):
        chunk = clean_ids[index : index + 200]
        placeholders = ",".join(["?"] * len(chunk))
        rows = conn.execute(
            f"""
            SELECT youtube_channel_id
            FROM discovery_leads
            WHERE youtube_channel_id IN ({placeholders})
            """,
            chunk,
        ).fetchall()
        existing.update(str(row[0] or "").strip() for row in rows if str(row[0] or "").strip())
    return existing


def _round_robin_candidates(candidate_map: Dict[str, List[Dict[str, str]]], *, limit: int) -> List[Dict[str, str]]:
    selected: List[Dict[str, str]] = []
    if limit <= 0:
        return selected
    keywords = list(candidate_map.keys())
    max_len = max((len(candidate_map.get(keyword) or []) for keyword in keywords), default=0)
    for index in range(max_len):
        for keyword in keywords:
            candidates = candidate_map.get(keyword) or []
            if index >= len(candidates):
                continue
            selected.append(candidates[index])
            if len(selected) >= limit:
                return selected
    return selected


def _ensure_discovery_run_keyword_stats_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_run_keyword_stats (
            id BIGSERIAL PRIMARY KEY,
            run_id BIGINT NOT NULL,
            run_started_at TIMESTAMP,
            keyword VARCHAR NOT NULL,
            keyword_queue_id BIGINT,
            raw_results INTEGER NOT NULL DEFAULT 0,
            unique_results INTEGER NOT NULL DEFAULT 0,
            new_candidates INTEGER NOT NULL DEFAULT 0,
            enriched INTEGER NOT NULL DEFAULT 0,
            icp_fit INTEGER NOT NULL DEFAULT 0,
            email_found INTEGER NOT NULL DEFAULT 0,
            cut_by_cap BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    if "icp_email_found" not in table_columns(conn, "discovery_run_keyword_stats"):
        conn.execute(
            """
            ALTER TABLE discovery_run_keyword_stats
            ADD COLUMN icp_email_found INTEGER NOT NULL DEFAULT 0
            """
        )
    if "category_id" not in table_columns(conn, "discovery_run_keyword_stats"):
        conn.execute("ALTER TABLE discovery_run_keyword_stats ADD COLUMN category_id BIGINT")
    ensure_discovery_keyword_unique_results(conn)


def _record_initial_discovery_run_keyword_stats(
    *,
    run_id: Optional[int],
    run_started_at: Any,
    queue_keyword_items: List[Dict[str, Any]],
    keywords: List[str],
    raw_counts: Dict[str, int],
    unique_counts: Dict[str, int],
    new_counts: Dict[str, int],
    selected_counts: Dict[str, int],
) -> None:
    if not run_id:
        return
    conn = None
    try:
        conn = get_db()
        _ensure_discovery_run_keyword_stats_table(conn)
        conn.execute("DELETE FROM discovery_run_keyword_stats WHERE run_id = ?", [run_id])
        queue_ids = {str(item.get("keyword") or "").strip().lower(): item.get("id") for item in queue_keyword_items}
        category_ids = {str(item.get("keyword") or "").strip().lower(): item.get("category_id") for item in queue_keyword_items}
        for keyword in keywords:
            lowered = keyword.lower()
            new_count = int(new_counts.get(lowered) or 0)
            enriched_count = int(selected_counts.get(lowered) or 0)
            conn.execute(
                """
                INSERT INTO discovery_run_keyword_stats (
                    run_id, run_started_at, keyword, keyword_queue_id, raw_results, unique_results,
                    new_candidates, enriched, icp_fit, email_found, icp_email_found, cut_by_cap, category_id,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """,
                [
                    run_id,
                    run_started_at,
                    keyword,
                    queue_ids.get(lowered),
                    int(raw_counts.get(lowered) or 0),
                    int(unique_counts.get(lowered) or 0),
                    new_count,
                    enriched_count < new_count,
                    category_ids.get(lowered),
                ],
            )
        conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Could not record initial discovery run keyword stats")
    finally:
        if conn:
            conn.close()


def _update_discovery_run_keyword_stats(
    *,
    run_id: Optional[int],
    keywords: List[str],
    results: List[Dict[str, Any]],
    new_counts: Dict[str, int],
) -> None:
    if not run_id:
        return
    metrics: Dict[str, Dict[str, int]] = {
        keyword.lower(): {"enriched": 0, "icp_fit": 0, "email_found": 0, "icp_email_found": 0}
        for keyword in keywords
    }
    for row in results:
        keyword = str(row.get("matched_keyword") or "").strip().lower()
        if keyword not in metrics:
            continue
        metrics[keyword]["enriched"] += 1
        if row.get("icp_fit") is True:
            metrics[keyword]["icp_fit"] += 1
        has_email = bool(str(row.get("creator_email") or "").strip())
        if has_email:
            metrics[keyword]["email_found"] += 1
        if row.get("icp_fit") is True and has_email:
            metrics[keyword]["icp_email_found"] += 1
    conn = None
    try:
        conn = get_db()
        _ensure_discovery_run_keyword_stats_table(conn)
        for keyword in keywords:
            lowered = keyword.lower()
            values = metrics.get(lowered) or {"enriched": 0, "icp_fit": 0, "email_found": 0, "icp_email_found": 0}
            new_count = int(new_counts.get(lowered) or 0)
            conn.execute(
                """
                UPDATE discovery_run_keyword_stats
                SET enriched = ?,
                    icp_fit = ?,
                    email_found = ?,
                    icp_email_found = ?,
                    cut_by_cap = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE run_id = ?
                  AND lower(keyword) = lower(?)
                """,
                [
                    int(values["enriched"]),
                    int(values["icp_fit"]),
                    int(values["email_found"]),
                    int(values["icp_email_found"]),
                    int(values["enriched"]) < new_count,
                    run_id,
                    keyword,
                ],
            )
        conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Could not update discovery run keyword stats")
    finally:
        if conn:
            conn.close()


def _load_recent_keyword_queue_terms(conn, *, limit: int = 10_000) -> List[str]:
    if not table_columns(conn, "keyword_queue"):
        return []
    rows = conn.execute(
        """
        SELECT keyword
        FROM keyword_queue
        WHERE COALESCE(keyword, '') <> ''
        ORDER BY COALESCE(updated_at, created_at) DESC NULLS LAST, id DESC
        LIMIT ?
        """,
        [max(1, min(int(limit or 10_000), 10_000))],
    ).fetchall()
    return [str(row[0] or "").strip() for row in rows if str(row[0] or "").strip()]


def _load_recent_llm_keyword_exclusions(conn, *, days: int = 14, limit: int = 10_000) -> List[str]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).replace(tzinfo=None)
    terms: List[str] = []
    rows = conn.execute(
        """
        SELECT keyword
        FROM keyword_queue
        WHERE COALESCE(keyword, '') <> ''
          AND COALESCE(updated_at, created_at) >= ?
        ORDER BY COALESCE(updated_at, created_at) DESC NULLS LAST, id DESC
        LIMIT ?
        """,
        [cutoff, max(1, min(int(limit or 10_000), 10_000))],
    ).fetchall()
    terms.extend(str(row[0] or "").strip() for row in rows if str(row[0] or "").strip())
    if table_columns(conn, "discovery_keyword_dry_runs"):
        rows = conn.execute(
            """
            SELECT keyword
            FROM discovery_keyword_dry_runs
            WHERE created_at >= ? AND COALESCE(keyword, '') <> ''
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            [cutoff, max(1, min(int(limit or 10_000), 10_000))],
        ).fetchall()
        terms.extend(str(row[0] or "").strip() for row in rows if str(row[0] or "").strip())
    return list(dict.fromkeys(terms))


def _load_keyword_queue_category_names(conn) -> List[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT c.name
        FROM keyword_queue q
        JOIN discovery_categories c ON c.id = q.category_id
        WHERE COALESCE(c.name, '') <> ''
        ORDER BY c.name ASC
        """
    ).fetchall()
    return [str(row[0] or "").strip() for row in rows if str(row[0] or "").strip()]


def _filter_new_queue_category_items(
    items: List[Dict[str, str]], existing_categories: List[str]
) -> tuple[List[Dict[str, str]], List[str]]:
    existing_normalized = {_normalized_discovery_name(category) for category in existing_categories if category}
    kept: List[Dict[str, str]] = []
    dropped: List[str] = []
    proposed_categories: set[str] = set()
    for item in items:
        category = _normalized_discovery_name(item.get("category"))
        keyword = str(item.get("keyword") or "").strip()
        if not category or category in existing_normalized or category in proposed_categories:
            if keyword:
                dropped.append(keyword)
            continue
        proposed_categories.add(category)
        kept.append(item)
    return kept, dropped


def _filter_existing_category_items(
    items: List[Dict[str, str]], existing_categories: List[str]
) -> tuple[List[Dict[str, str]], List[str]]:
    canonical = {
        _normalized_discovery_name(category): str(category).strip()
        for category in existing_categories
        if str(category or "").strip()
    }
    kept: List[Dict[str, str]] = []
    dropped: List[str] = []
    for item in items:
        keyword = str(item.get("keyword") or "").strip()
        category = canonical.get(_normalized_discovery_name(item.get("category")))
        if not category:
            if keyword:
                dropped.append(keyword)
            continue
        kept.append({"keyword": keyword, "category": category})
    return kept, dropped


def _record_keyword_generation_items(
    conn,
    *,
    generation_id: str,
    lane: str,
    proposed_items: List[Dict[str, str]],
    accepted_items: List[Dict[str, str]],
    rejection_reasons: Dict[str, str],
) -> None:
    if not table_columns(conn, "discovery_keyword_generation_items"):
        current_app.logger.warning(
            "Discovery keyword generation audit table missing; lane=%s generation_id=%s",
            lane,
            generation_id,
        )
        return
    accepted = {str(item.get("keyword") or "").strip().lower() for item in accepted_items}
    for position, item in enumerate(proposed_items, start=1):
        keyword = str(item.get("keyword") or "").strip()
        if not keyword:
            continue
        lowered = keyword.lower()
        is_accepted = lowered in accepted
        conn.execute(
            """
            INSERT INTO discovery_keyword_generation_items (
                generation_id, lane, position, keyword, category, decision, reason, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            [
                generation_id,
                lane,
                position,
                keyword,
                str(item.get("category") or "").strip(),
                "accepted" if is_accepted else "rejected",
                "" if is_accepted else rejection_reasons.get(lowered, "filtered_out"),
            ],
        )


def _record_keyword_dry_run_items(conn, items: List[Dict[str, str]]) -> None:
    if not table_columns(conn, "discovery_keyword_dry_runs"):
        raise RuntimeError("discovery_keyword_dry_runs table is missing; run its migration first")
    for item in items:
        conn.execute(
            """
            INSERT INTO discovery_keyword_dry_runs (keyword, category, created_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            """,
            [str(item.get("keyword") or "").strip(), str(item.get("category") or "").strip()],
        )


def count_eligible_keyword_queue(conn) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*)
        FROM keyword_queue
        WHERE status = 'queued'
          AND (next_run_at IS NULL OR next_run_at <= CURRENT_TIMESTAMP)
        """
    ).fetchone()
    return int((row[0] if row else 0) or 0)


def generate_seed_keywords_into_queue(
    existing_keywords: Optional[List[str]] = None,
    *,
    persist: bool = True,
    record_dry_run: bool = False,
) -> Dict[str, Any]:
    """Generate keywords with no database connection alive during any LLM call."""
    if persist:
        from app.video_shorts.services.discovery_automation import discovery_auto_keywords_enabled

        if not discovery_auto_keywords_enabled():
            return {
                "success": False,
                "generated": 0,
                "generated_raw": 0,
                "newly_enqueued": 0,
                "already_present": 0,
                "keywords": [],
                "dropped_keywords": [],
                "seed_pool_count": 0,
                "disabled": True,
                "errors": [{"error": "auto_keywords_disabled", "message": "Automatic discovery keywords are disabled."}],
            }
    read_conn = get_db()
    try:
        ensure_starting_discovery_categories(read_conn)
        pool = load_seed_pool(read_conn)
        existing_profile = read_conn.execute("SELECT profile_text FROM icp_profile WHERE id = 1").fetchone()
        profile_text = str((existing_profile or [None])[0] or "").strip()
        exclusions = list(existing_keywords or []) or _load_recent_llm_keyword_exclusions(read_conn, days=14, limit=10_000)
        existing_queue_categories = _load_keyword_queue_category_names(read_conn)
        exhaustion = _load_discovery_exhaustion_signals(read_conn, days=14, keyword_limit=60, category_limit=20)
        metrics = [
            item
            for item in _load_discovery_category_metrics(read_conn, days=14)
            if item.get("status") in DISCOVERY_CATEGORY_ACTIVE_STATUSES
        ]
        blocked = [
            item["name"]
            for item in _load_discovery_categories(
                read_conn,
                statuses=set(DISCOVERY_CATEGORY_BLOCKED_STATUSES) | {"testing"},
            )
        ]
        read_conn.commit()
    except Exception:
        read_conn.rollback()
        raise
    finally:
        read_conn.close()
    if not pool and not _openai_client:
        return {
            "success": False,
            "generated": 0,
            "generated_raw": 0,
            "newly_enqueued": 0,
            "already_present": 0,
            "keywords": [],
            "dropped_keywords": [],
            "seed_pool_count": 0,
            "errors": [{"error": "no_seed_pool", "message": "No seed profiles are available."}],
        }
    exhaustion_keywords = [
        str(item.get("keyword") or "").strip()
        for item in exhaustion.get("low_yield_keywords", [])
        if str(item.get("keyword") or "").strip()
    ]
    blocked_keywords = list(exclusions or []) + exhaustion_keywords
    generated_raw_count = 0
    dropped_keywords: List[str] = []
    keywords: List[str] = []
    all_kept_items: List[Dict[str, str]] = []
    lane_counts: Dict[str, Dict[str, int]] = {}
    lane_keywords: Dict[str, List[str]] = {}
    lane_sources = [
        ("seed", DISCOVERY_KEYWORD_LANE_TARGETS["seed"]),
        ("icp_exploration", DISCOVERY_KEYWORD_LANE_TARGETS["icp_exploration"]),
        ("category_deepening", DISCOVERY_KEYWORD_LANE_TARGETS["category_deepening"]),
    ]
    discovery_context = {
        "metrics": metrics,
        "blocked": blocked,
        "exhaustion": exhaustion,
        "existing_queue_categories": existing_queue_categories,
    }
    generated_by_lane: List[tuple[str, str, List[Dict[str, str]], List[Dict[str, str]], Dict[str, Any], Dict[str, str]]] = []
    active_category_names = [str(item.get("name") or "").strip() for item in metrics if str(item.get("name") or "").strip()]

    for lane, target in lane_sources:
        if target <= 0:
            continue
        try:
            raw_items = (
                _generate_seed_search_keyword_items(pool, existing_keywords=blocked_keywords, discovery_context=discovery_context)
                if lane == "seed" and pool
                else _generate_icp_definition_keyword_items(discovery_context, lane=lane)
            )
        except Exception as exc:
            current_app.logger.exception("Discovery %s keyword generation failed", lane)
            lane_counts[lane] = {"generated_raw": 0, "kept": 0, "newly_enqueued": 0, "already_present": 0}
            dropped_keywords.append(f"{lane}: {str(exc) or 'generation_failed'}")
            continue
        generation_id = str(uuid4())
        if lane == "category_deepening":
            category_items, category_dropped = _filter_existing_category_items(raw_items, active_category_names)
            category_rejection_reason = "category_not_existing_or_active"
        else:
            category_items, category_dropped = _filter_new_queue_category_items(raw_items, existing_queue_categories)
            category_rejection_reason = "category_already_exists"
        filtered = _filter_generated_keyword_items(
            category_items,
            blocked_keywords=blocked_keywords,
            profile_text=profile_text,
            limit=target,
            blocked_categories=blocked,
            apply_profile_filter=lane != "icp_exploration",
        )
        generated_raw_count += int(filtered.get("generated_raw") or 0)
        kept_items = list(filtered.get("items") or [])
        all_kept_items.extend(kept_items)
        dropped_keywords.extend(category_dropped)
        dropped_keywords.extend(filtered.get("dropped_keywords") or [])
        rejection_reasons = dict(filtered.get("rejection_reasons") or {})
        rejection_reasons.update(
            {str(keyword).strip().lower(): category_rejection_reason for keyword in category_dropped}
        )
        generated_by_lane.append((lane, generation_id, raw_items, kept_items, filtered, rejection_reasons))
        blocked_keywords.extend([item["keyword"] for item in kept_items])

    write_conn = get_db()
    try:
        for lane, generation_id, proposed_items, kept_items, filtered, rejection_reasons in generated_by_lane:
            if persist:
                queue_counts = _insert_category_keyword_items_into_queue(
                    write_conn,
                    kept_items,
                    source="llm",
                    priority=100,
                    due_now=False,
                    blocked_categories=blocked,
                )
                inserted_keywords = list(queue_counts.get("keywords") or [])
            else:
                queue_counts = {"newly_enqueued": 0, "already_present": 0}
                inserted_keywords = [str(item.get("keyword") or "").strip() for item in kept_items]
            keywords.extend(inserted_keywords)
            lane_keywords[lane] = inserted_keywords
            lane_counts[lane] = {
                "generated_raw": int(filtered.get("generated_raw") or 0),
                "kept": len(kept_items),
                "newly_enqueued": int(queue_counts["newly_enqueued"]),
                "already_present": int(queue_counts["already_present"]),
            }
            _record_keyword_generation_items(
                write_conn,
                generation_id=generation_id,
                lane=lane,
                proposed_items=proposed_items,
                accepted_items=kept_items,
                rejection_reasons=rejection_reasons,
            )

        if record_dry_run and len(all_kept_items) != DISCOVERY_LLM_DAILY_TARGET:
            raise RuntimeError(
                f"Expected {DISCOVERY_LLM_DAILY_TARGET} dry-run keywords, got {len(all_kept_items)}"
            )
        if record_dry_run:
            _record_keyword_dry_run_items(write_conn, all_kept_items)

        if persist and existing_profile:
            write_conn.execute(
            """
            UPDATE icp_profile
            SET keywords_json = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1
            """,
            [json.dumps(keywords, ensure_ascii=False)],
        )
        elif persist:
            write_conn.execute(
            """
            INSERT INTO icp_profile (id, profile_text, keywords_json, updated_at)
            VALUES (1, ?, ?, CURRENT_TIMESTAMP)
            """,
                [profile_text, json.dumps(keywords, ensure_ascii=False)],
            )
        write_conn.commit()
    except Exception:
        write_conn.rollback()
        raise
    finally:
        write_conn.close()

    return {
        "success": True,
        "generated": len(keywords),
        "generated_raw": generated_raw_count,
        "newly_enqueued": sum(lane["newly_enqueued"] for lane in lane_counts.values()),
        "already_present": sum(lane["already_present"] for lane in lane_counts.values()),
        "keywords": keywords,
        "keyword_items": all_kept_items,
        "dropped_keywords": dropped_keywords,
        "seed_pool_count": len(pool),
        "lane_counts": lane_counts,
        "lane_keywords": lane_keywords,
        "lane_targets": DISCOVERY_KEYWORD_LANE_TARGETS,
        "errors": [],
        "dry_run": not persist,
    }


def _load_queue_keywords(conn, take_n: int) -> List[Dict[str, Any]]:
    columns = table_columns(conn, "keyword_queue")
    category_sql = "q.category_id" if "category_id" in columns else "NULL AS category_id"
    rows = conn.execute(
        f"""
        SELECT q.id, q.keyword, {category_sql}, c.name, q.source
        FROM keyword_queue q
        LEFT JOIN discovery_categories c ON c.id = q.category_id
        WHERE q.status = 'queued'
          AND q.source = 'manual'
        ORDER BY q.priority DESC, q.created_at ASC, q.id ASC
        LIMIT ?
        """,
        [take_n],
    ).fetchall()
    return [
        {
            "id": row[0],
            "keyword": str(row[1] or "").strip(),
            "category_id": row[2],
            "category": str(row[3] or "").strip() if len(row) > 3 else "",
            "source": str(row[4] or "").strip() if len(row) > 4 else "",
        }
        for row in rows
        if str(row[1] or "").strip()
    ]


def _update_keyword_queue_after_run(
    conn,
    queue_keywords: List[Dict[str, Any]],
    results: List[Dict[str, Any]],
    *,
    fully_enriched_by_keyword: Optional[Dict[str, bool]] = None,
) -> Dict[str, int]:
    qualified_by_keyword: Dict[str, int] = {}
    for row in results:
        keyword = str(row.get("matched_keyword") or "").strip()
        if not keyword:
            continue
        if _lead_discovery_status(row) == "icp_qualified":
            qualified_by_keyword[keyword.lower()] = qualified_by_keyword.get(keyword.lower(), 0) + 1
    for item in queue_keywords:
        keyword = str(item.get("keyword") or "").strip()
        found_count = int(qualified_by_keyword.get(keyword.lower(), 0))
        conn.execute(
            """
            UPDATE keyword_queue
            SET times_searched = times_searched + 1,
                last_searched_at = CURRENT_TIMESTAMP,
                found_count = found_count + ?,
                status = ?,
                next_run_at = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [found_count, "searched", None, item["id"]],
        )
    return {str(item["keyword"]): int(qualified_by_keyword.get(str(item["keyword"]).lower(), 0)) for item in queue_keywords}


@video_shorts_bp.route("/api/admin/keyword-queue/delete", methods=["POST"])
def admin_keyword_queue_delete():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"deleted": 0})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("ids") or payload.get("keyword_ids") or []
    raw_texts = payload.get("texts") or payload.get("keywords") or []
    delete_searched = bool(payload.get("delete_searched") or payload.get("all_searched"))
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    if isinstance(raw_texts, str):
        raw_texts = [raw_texts]
    keyword_ids: List[int] = []
    seen_ids = set()
    for raw_id in raw_ids if isinstance(raw_ids, list) else []:
        try:
            keyword_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if keyword_id > 0 and keyword_id not in seen_ids:
            seen_ids.add(keyword_id)
            keyword_ids.append(keyword_id)
    keyword_texts: List[str] = []
    seen_texts = set()
    for raw_text in raw_texts if isinstance(raw_texts, list) else []:
        keyword = " ".join(str(raw_text or "").strip().split())[:120]
        lowered = keyword.lower()
        if keyword and lowered not in seen_texts:
            seen_texts.add(lowered)
            keyword_texts.append(keyword)
    if not keyword_ids and not keyword_texts and not delete_searched:
        return jsonify(
            {
                "success": False,
                "deleted": 0,
                "errors": [{"error": "bad_request", "message": "Provide keyword ids, keyword texts, or delete_searched."}],
            }
        ), 400

    conn = None
    try:
        conn = get_db()
        if not table_columns(conn, "keyword_queue"):
            return jsonify(
                {
                    "success": False,
                    "deleted": 0,
                    "errors": [{"error": "keyword_queue_missing", "message": "keyword_queue table is not available."}],
                }
            ), 500
        clauses = []
        params: List[Any] = []
        if keyword_ids:
            placeholders = ", ".join(["?"] * len(keyword_ids))
            clauses.append(f"id IN ({placeholders})")
            params.extend(keyword_ids)
        if keyword_texts:
            placeholders = ", ".join(["lower(?)"] * len(keyword_texts))
            clauses.append(f"lower(keyword) IN ({placeholders})")
            params.extend(keyword_texts)
        if delete_searched:
            clauses.append("(times_searched > 0 OR last_searched_at IS NOT NULL OR status = 'searched')")
        result = conn.execute(f"DELETE FROM keyword_queue WHERE {' OR '.join(clauses)}", params)
        deleted = int(getattr(result, "rowcount", 0) or 0)
        conn.commit()
        return jsonify({"success": True, "deleted": deleted, "errors": []})
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Keyword queue delete failed")
        return jsonify(
            {
                "success": False,
                "deleted": 0,
                "errors": [{"error": "keyword_queue_delete_failed", "message": str(exc) or "Keyword delete failed."}],
            }
        ), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/youtube-channel-diagnose", methods=["POST"])
def admin_youtube_channel_diagnose():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"error": "unauthorized", "message": "Admin session required."}), 401
    if (current_user.get("role") or "").strip().lower() != "admin":
        return jsonify({"error": "forbidden", "message": "Admin access required."}), 403

    payload = request.get_json(silent=True) or {}
    raw_url = str(payload.get("url") or "").strip()
    if not raw_url:
        return jsonify({"error": "bad_request", "message": "Request body must include a YouTube url."}), 400

    try:
        resolved_channel_id, video_meta, resolve_error = _resolve_channel_context(raw_url)
        if resolve_error:
            code, message = resolve_error
            status = 400 if code in {"missing_url", "invalid_url"} else 404
            return jsonify({"error": code, "message": message}), status

        diagnosis = diagnose_channel(
            resolved_channel_id,
            video_meta=video_meta,
            min_longform_seconds=60,
            short_max_seconds=60,
            email_video_description_limit=0,
            count_unknown_as_short=True,
        )
        outreach_detail = None
        already_added = False
        channel_video_count = 0
        try:
            conn = get_db_readonly()
        except RuntimeError as exc:
            message = str(exc or "").strip()
            return jsonify({"error": "server_config", "message": message or "Database is not configured."}), 500
        try:
            outreach_detail = _load_admin_global_outreach_match(conn, resolved_channel_id)
            channel_video_count = _count_videos_for_creator_channel(conn, resolved_channel_id)
            candidate_video_id = str((video_meta or {}).get("video_id") or "").strip()
            active_brand_id = str(current_brand_id() or "").strip() or None
            if candidate_video_id and active_brand_id:
                local_channel = _resolve_brand_local_uploads_channel(conn, active_brand_id)
                if local_channel:
                    already_added = _video_already_in_bucket(
                        conn,
                        candidate_video_id,
                        local_channel.get("channel_id"),
                    )
        finally:
            conn.close()
        return jsonify(
            {
                "channel_id": resolved_channel_id,
                "channel_title": diagnosis.get("channel_title"),
                "subscriber_count": diagnosis.get("subscriber_count"),
                "creator_name": diagnosis.get("creator_name"),
                "creator_email": diagnosis.get("creator_email"),
                "email_source": diagnosis.get("email_source"),
                "eligible": diagnosis.get("eligible"),
                "gate_subscriber": diagnosis.get("gate_subscriber"),
                "gate_cadence": diagnosis.get("gate_cadence"),
                "longform_last_60d": diagnosis.get("longform_last_60d"),
                "shorts_last_15d": diagnosis.get("shorts_last_15d"),
                "shorts_color": diagnosis.get("shorts_color"),
                "shorts_window": diagnosis.get("shorts_window"),
                "latest_short_date": diagnosis.get("latest_short_date"),
                "already_added": already_added,
                "already_reached": bool(outreach_detail),
                "channel_already_in_minti": channel_video_count > 0,
                "channel_video_count": channel_video_count,
                "outreach_detail": outreach_detail,
            }
        )
    except YoutubeApiError as exc:
        env_message = _youtube_env_error_message(exc)
        if env_message:
            return jsonify({"error": "server_config", "message": env_message}), 500
        message = str(exc or "").strip() or "YouTube API request failed."
        status = 404 if "not found" in message.lower() else 502
        return jsonify({"error": "youtube_api_error", "message": message}), status
    except RuntimeError as exc:
        message = str(exc or "").strip()
        if "database" in message.lower():
            return jsonify({"error": "server_config", "message": message}), 500
        current_app.logger.exception("Unexpected runtime error in admin YouTube diagnose endpoint")
        return jsonify({"error": "server_error", "message": message or "Unexpected server error."}), 500
    except Exception:
        current_app.logger.exception("Unexpected error in admin YouTube diagnose endpoint")
        return jsonify({"error": "server_error", "message": "Unexpected server error."}), 500


def run_lead_discovery_payload(payload: Dict[str, Any]) -> tuple[Dict[str, Any], int]:
    niche = " ".join(str(payload.get("niche") or "").strip().split())
    supplied_keywords = _normalize_discovery_keywords(payload.get("keywords"))
    discovery_run_id = _coerce_int_param(payload.get("discovery_run_id"), 0, minimum=0, maximum=10_000_000_000)
    discovery_run_started_at = payload.get("discovery_run_started_at")
    use_queue = bool(payload.get("use_queue"))
    take_n = _coerce_int_param(
        payload.get("take_n"),
        LEAD_DISCOVERY_QUEUE_TAKE_DEFAULT,
        minimum=1,
        maximum=LEAD_DISCOVERY_QUEUE_TAKE_MAX,
    )
    queue_keyword_items: List[Dict[str, Any]] = []
    max_keywords = _coerce_int_param(
        payload.get("max_keywords"),
        5,
        minimum=1,
        maximum=LEAD_DISCOVERY_MAX_KEYWORDS,
    )
    max_results_per_keyword = _coerce_int_param(
        payload.get("max_results_per_keyword"),
        20,
        minimum=1,
        maximum=LEAD_DISCOVERY_MAX_RESULTS_PER_KEYWORD,
    )
    max_channels_enriched = _coerce_int_param(
        payload.get("max_channels_enriched"),
        50,
        minimum=1,
        maximum=LEAD_DISCOVERY_MAX_CHANNELS_ENRICHED,
    )
    min_longform_seconds = _coerce_int_param(
        payload.get("min_longform_seconds"),
        LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_SECONDS,
        minimum=0,
        maximum=3600,
    )
    short_max_seconds = _coerce_int_param(
        payload.get("short_max_seconds"),
        LEAD_DISCOVERY_DEFAULT_SHORT_MAX_SECONDS,
        minimum=0,
        maximum=600,
    )
    lang = re.sub(r"[^A-Za-z-]", "", str(payload.get("lang") or "en").strip())[:12] or "en"
    region = re.sub(r"[^A-Za-z]", "", str(payload.get("region") or "US").strip()).upper()[:2] or "US"
    ai_icp = bool(payload.get("ai_icp"))
    errors: List[Dict[str, Any]] = []

    if use_queue:
        conn = None
        try:
            conn = get_db()
            if not table_columns(conn, "keyword_queue"):
                return {
                    "success": False,
                    "keywords": [],
                    "queue_mode": True,
                    "queue_taken": 0,
                    "keyword_found_counts": {},
                    "search_calls": 0,
                    "enrichment_read_calls": 0,
                    "results": [],
                    "errors": [{"error": "keyword_queue_missing", "message": "keyword_queue table is not available."}],
                }, 500
            queue_keyword_items = _load_queue_keywords(conn, take_n)
        finally:
            if conn:
                conn.close()
        supplied_keywords = [item["keyword"] for item in queue_keyword_items]
        max_keywords = max(max_keywords, len(supplied_keywords))

    queue_categories = {
        str(item.get("keyword") or "").strip().casefold(): str(item.get("category") or "").strip()
        for item in queue_keyword_items
    }

    if not use_queue and not niche and not supplied_keywords:
        return {
            "success": False,
            "keywords": [],
            "search_calls": 0,
            "enrichment_read_calls": 0,
            "results": [],
            "errors": [{"error": "bad_request", "message": "Provide a niche or keywords."}],
        }, 400

    try:
        keywords = supplied_keywords[:max_keywords] if use_queue else (supplied_keywords[:max_keywords] or _generate_lead_discovery_keywords(niche, max_keywords, lang))
    except Exception as exc:
        current_app.logger.exception("Lead discovery keyword generation failed")
        return {
            "success": False,
            "keywords": [],
            "search_calls": 0,
            "enrichment_read_calls": 0,
            "results": [],
            "errors": [{"error": "keyword_generation_failed", "message": str(exc) or "Keyword generation failed."}],
        }, 500
    keywords = keywords[:max_keywords]
    if not keywords:
        return {
            "success": False,
            "keywords": [],
            "queue_mode": use_queue,
            "queue_taken": 0,
            "keyword_found_counts": {},
            "search_calls": 0,
            "enrichment_read_calls": 0,
            "results": [],
            "errors": [{"error": "no_keywords", "message": "No queued keywords are available." if use_queue else "No usable keywords were generated."}],
        }, 400

    search_calls = 0
    raw_search_items = 0
    raw_counts_by_keyword: Dict[str, int] = {}
    unique_counts_by_keyword: Dict[str, int] = {}
    searched_candidates_by_keyword: Dict[str, List[Dict[str, str]]] = {}
    published_after = _discovery_search_published_after()
    for keyword in keywords:
        keyword_candidates: List[Dict[str, str]] = []
        keyword_seen_channel_ids: set[str] = set()
        keyword_raw_count = 0
        for video_duration in DISCOVERY_SEARCH_VIDEO_DURATIONS:
            try:
                search_calls += 1
                candidates, raw_count = _search_youtube_channels_for_keyword(
                    keyword,
                    max_results=max_results_per_keyword,
                    lang=lang,
                    region=region,
                    video_duration=video_duration,
                    published_after=published_after,
                )
                raw_search_items += raw_count
                keyword_raw_count += raw_count
                for candidate in candidates:
                    channel_id = str(candidate.get("channel_id") or "").strip()
                    if not channel_id or channel_id in keyword_seen_channel_ids:
                        continue
                    keyword_seen_channel_ids.add(channel_id)
                    keyword_candidates.append(candidate)
            except YoutubeApiError as exc:
                errors.append(
                    {
                        "error": "youtube_search_error",
                        "keyword": keyword,
                        "video_duration": video_duration,
                        "message": str(exc),
                    }
                )
            except Exception as exc:
                current_app.logger.exception(
                    "Lead discovery search failed for keyword=%s duration=%s",
                    keyword,
                    video_duration,
                )
                errors.append(
                    {
                        "error": "search_failed",
                        "keyword": keyword,
                        "video_duration": video_duration,
                        "message": str(exc) or "Search failed.",
                    }
                )
        raw_counts_by_keyword[keyword.lower()] = keyword_raw_count
        unique_counts_by_keyword[keyword.lower()] = len(keyword_candidates)
        searched_candidates_by_keyword[keyword] = keyword_candidates

    all_candidate_ids = [
        str(candidate.get("channel_id") or "").strip()
        for candidates in searched_candidates_by_keyword.values()
        for candidate in candidates
        if str(candidate.get("channel_id") or "").strip()
    ]
    existing_discovery_ids: set[str] = set()
    if all_candidate_ids:
        conn = None
        try:
            conn = get_db_readonly()
            existing_discovery_ids = _existing_discovery_channel_ids(conn, all_candidate_ids)
        except Exception:
            current_app.logger.exception("Could not load existing discovery channel ids before candidate cap")
        finally:
            if conn:
                conn.close()

    new_candidates_by_keyword: Dict[str, List[Dict[str, str]]] = {}
    new_counts_by_keyword: Dict[str, int] = {}
    seen_new_channel_ids: set[str] = set()
    for keyword in keywords:
        new_candidates: List[Dict[str, str]] = []
        for candidate in searched_candidates_by_keyword.get(keyword) or []:
            channel_id = str(candidate.get("channel_id") or "").strip()
            if not channel_id:
                continue
            if channel_id in existing_discovery_ids or channel_id in seen_new_channel_ids:
                continue
            seen_new_channel_ids.add(channel_id)
            new_candidates.append(candidate)
        new_candidates_by_keyword[keyword] = new_candidates
        new_counts_by_keyword[keyword.lower()] = len(new_candidates)

    quota_counter = {"enrichment_read_calls": 0}
    results: List[Dict[str, Any]] = []
    persistence_counts = {"inserted": 0, "updated": 0, "skipped": 0, "failed": 0}
    enrichment_candidates = _round_robin_candidates(new_candidates_by_keyword, limit=max_channels_enriched)
    selected_counts_by_keyword: Dict[str, int] = {}
    for candidate in enrichment_candidates:
        keyword = str(candidate.get("matched_keyword") or "").strip().lower()
        selected_counts_by_keyword[keyword] = selected_counts_by_keyword.get(keyword, 0) + 1
    _record_initial_discovery_run_keyword_stats(
        run_id=discovery_run_id or None,
        run_started_at=discovery_run_started_at,
        queue_keyword_items=queue_keyword_items,
        keywords=keywords,
        raw_counts=raw_counts_by_keyword,
        unique_counts=unique_counts_by_keyword,
        new_counts=new_counts_by_keyword,
        selected_counts=selected_counts_by_keyword,
    )
    enrichment_channel_ids = [
        str(candidate.get("channel_id") or "").strip()
        for candidate in enrichment_candidates
        if str(candidate.get("channel_id") or "").strip()
    ]
    channel_meta_by_id: Dict[str, Dict[str, Any]] = {}
    recent_uploads_by_channel: Dict[str, List[Dict[str, Any]]] = {}
    video_stats_by_channel: Dict[str, Dict[str, Dict[str, Any]]] = {}
    if enrichment_channel_ids:
        unique_channel_ids = list(dict.fromkeys(enrichment_channel_ids))
        _increment_enrichment_counter(quota_counter, (len(unique_channel_ids) + 49) // 50)
        _increment_enrichment_method_counter(quota_counter, "channels.list", (len(unique_channel_ids) + 49) // 50)
        channel_meta_by_id = fetch_channel_metadata_batch(
            unique_channel_ids,
            quota_feature="discovery_enrichment",
        )
        all_video_ids: List[str] = []
        video_ids_by_channel: Dict[str, List[str]] = {}
        for channel_id in unique_channel_ids:
            channel_meta = channel_meta_by_id.get(channel_id) or {}
            uploads_playlist_id = str(channel_meta.get("uploads_playlist_id") or "").strip()
            if not uploads_playlist_id:
                continue
            try:
                uploads = _collect_recent_uploads(
                    uploads_playlist_id,
                    limit=UPLOAD_SAMPLE_SIZE,
                    quota_counter=quota_counter,
                )
            except Exception:
                current_app.logger.exception("Could not collect discovery uploads for channel=%s", channel_id)
                uploads = []
            recent_uploads_by_channel[channel_id] = uploads
            video_ids = [str(item.get("video_id") or "").strip() for item in uploads if str(item.get("video_id") or "").strip()]
            video_ids_by_channel[channel_id] = video_ids
            all_video_ids.extend(video_ids)
        video_details = _fetch_video_details(
            list(dict.fromkeys(all_video_ids)),
            quota_counter=quota_counter,
        )
        for channel_id, video_ids in video_ids_by_channel.items():
            video_stats_by_channel[channel_id] = {
                video_id: video_details.get(video_id) or {}
                for video_id in video_ids
                if video_id in video_details
            }
    channels_enriched = 0
    already_lead_skipped = 0
    dismissed_skipped = 0
    content_categories: List[str] = []
    if ai_icp:
        conn = get_db()
        try:
            ensure_content_category_schema(conn)
            content_categories = load_active_content_categories(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    for candidate in enrichment_candidates:
        channel_id = candidate["channel_id"]
        try:
            existing_lead = None
            dismissed_lead = None
            conn = None
            try:
                conn = get_db_readonly()
                existing_lead = _lead_discovery_existing_lead(conn, channel_id)
                if not existing_lead:
                    dismissed_lead = _lead_discovery_dismissed(conn, channel_id)
            finally:
                if conn:
                    conn.close()
            if existing_lead:
                already_lead_skipped += 1
                matched_keyword = str(candidate.get("matched_keyword") or "").strip()
                persistence_result = _persist_already_lead_discovery_row(channel_id, matched_keyword, existing_lead)
                if persistence_result in persistence_counts:
                    persistence_counts[persistence_result] += 1
                results.append(
                    {
                        "channel_id": channel_id,
                        "channel_url": f"https://www.youtube.com/channel/{channel_id}",
                        "matched_keyword": matched_keyword,
                        "status": "already_lead",
                        "already_lead": True,
                        "already_lead_source": existing_lead.get("source"),
                        "autopilot_lead_id": existing_lead.get("autopilot_lead_id"),
                    }
                )
                continue
            if dismissed_lead:
                dismissed_skipped += 1
                matched_keyword = str(candidate.get("matched_keyword") or "").strip()
                results.append(
                    {
                        "channel_id": channel_id,
                        "channel_url": f"https://www.youtube.com/channel/{channel_id}",
                        "matched_keyword": matched_keyword,
                        "status": "dismissed",
                        "dismissed": True,
                        "discovery_lead_id": dismissed_lead.get("id"),
                    }
                )
                continue
            channels_enriched += 1
            row = diagnose_channel(
                channel_id,
                quota_counter=quota_counter,
                channel_meta=channel_meta_by_id.get(channel_id),
                subscriber_info=channel_meta_by_id.get(channel_id),
                recent_uploads=recent_uploads_by_channel.get(channel_id),
                stats_map=video_stats_by_channel.get(channel_id),
                min_longform_seconds=min_longform_seconds,
                short_max_seconds=short_max_seconds,
                resolve_email=False,
            )
            row["matched_keyword"] = candidate.get("matched_keyword")
            row["category"] = queue_categories.get(
                str(candidate.get("matched_keyword") or "").strip().casefold(),
                niche,
            )
            row["channel_url"] = f"https://www.youtube.com/channel/{channel_id}"
            _evaluate_discovery_candidate(
                row,
                niche=row.get("category") or niche or candidate.get("matched_keyword") or "",
                ai_icp=ai_icp,
                run_id=discovery_run_id or None,
            )
            _classify_new_discovery_content_category(row, categories=content_categories)
            row.pop("_email_candidate_descriptions", None)
            persistence_result = _persist_discovery_lead(row)
            if persistence_result in persistence_counts:
                persistence_counts[persistence_result] += 1
            results.append(row)
        except YoutubeApiError as exc:
            errors.append({"error": "youtube_enrichment_error", "channel_id": channel_id, "message": str(exc)})
        except Exception as exc:
            current_app.logger.exception("Lead discovery enrichment failed for channel=%s", channel_id)
            errors.append({"error": "enrichment_failed", "channel_id": channel_id, "message": str(exc) or "Enrichment failed."})

    _update_discovery_run_keyword_stats(
        run_id=discovery_run_id or None,
        keywords=keywords,
        results=results,
        new_counts=new_counts_by_keyword,
    )

    def _passes_default_thresholds(row: Dict[str, Any]) -> bool:
        try:
            subscribers = int(row.get("subscriber_count") or -1)
        except Exception:
            subscribers = -1
        try:
            longform_count = int(row.get("longform_last_60d") or 0)
        except Exception:
            longform_count = 0
        try:
            shorts_count = int(row.get("shorts_last_15d") or 0)
        except Exception:
            shorts_count = 0
        return (
            LEAD_DISCOVERY_DEFAULT_MIN_SUBSCRIBERS <= subscribers <= LEAD_DISCOVERY_DEFAULT_MAX_SUBSCRIBERS
            and longform_count >= LEAD_DISCOVERY_DEFAULT_MIN_LONGFORM_60D
            and shorts_count <= LEAD_DISCOVERY_DEFAULT_MAX_SHORTS_15D
        )

    keyword_found_counts: Dict[str, int] = {}
    if use_queue and queue_keyword_items:
        conn = None
        try:
            conn = get_db()
            fully_enriched_by_keyword = {
                keyword.lower(): int(selected_counts_by_keyword.get(keyword.lower()) or 0) >= int(new_counts_by_keyword.get(keyword.lower()) or 0)
                for keyword in keywords
            }
            keyword_found_counts = _update_keyword_queue_after_run(
                conn,
                queue_keyword_items,
                results,
                fully_enriched_by_keyword=fully_enriched_by_keyword,
            )
            conn.commit()
        except Exception:
            if conn:
                try:
                    conn.rollback()
                except Exception:
                    pass
            current_app.logger.exception("Keyword queue update failed after discovery run")
            errors.append({"error": "keyword_queue_update_failed", "message": "Discovery completed, but keyword queue metrics could not be updated."})
        finally:
            if conn:
                conn.close()

    auto_trakk = _enqueue_auto_trakk_if_needed(results)

    return {
        "success": not errors or bool(results),
        "keywords": keywords,
        "search_calls": search_calls,
        "enrichment_read_calls": int(quota_counter.get("enrichment_read_calls") or 0),
        "enrichment_calls_by_method": quota_counter.get("enrichment_calls_by_method") or {},
        "raw_search_items": raw_search_items,
        "unique_channel_ids": len(seen_new_channel_ids),
        "channels_enriched": channels_enriched,
        "already_lead_skipped": already_lead_skipped,
        "dismissed_skipped": dismissed_skipped,
        "rows_returned": len(results),
        "rows_passing_default_thresholds": sum(1 for row in results if _passes_default_thresholds(row)),
        "persistence": persistence_counts,
        "results": results,
        "errors": errors,
        "queue_mode": use_queue,
        "queue_taken": len(queue_keyword_items),
        "keyword_found_counts": keyword_found_counts,
        "auto_trakk": auto_trakk,
    }, 200


@video_shorts_bp.route("/api/admin/lead-discovery-test", methods=["POST"])
def admin_lead_discovery_test():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"success": False, "errors": [{"error": "unauthorized", "message": "Admin session required."}]}), 401
    if (current_user.get("role") or "").strip().lower() != "admin":
        return jsonify({"success": False, "errors": [{"error": "forbidden", "message": "Admin access required."}]}), 403

    response_payload, status = run_lead_discovery_payload(request.get_json(silent=True) or {})
    return jsonify(response_payload), status


@video_shorts_bp.route("/api/admin/discovery-promote-seed", methods=["POST"])
def admin_discovery_promote_seed():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"promoted": 0, "skipped": [], "summaries_created": 0})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("lead_ids") or payload.get("leadIds") or []
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    lead_ids: List[int] = []
    seen_ids = set()
    for raw_id in raw_ids if isinstance(raw_ids, list) else []:
        try:
            lead_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if lead_id > 0 and lead_id not in seen_ids:
            seen_ids.add(lead_id)
            lead_ids.append(lead_id)
    if not lead_ids:
        return jsonify(
            {
                "success": False,
                "promoted": 0,
                "skipped": [{"id": None, "reason": "Provide at least one lead id."}],
                "summaries_created": 0,
                "errors": [{"error": "bad_request", "message": "Provide lead_ids."}],
            }
        ), 400

    promoted = 0
    summaries_created = 0
    skipped: List[Dict[str, Any]] = []
    conn = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        missing_columns = [column for column in ("is_seed", "promoted_at", "seed_notes") if column not in columns]
        if missing_columns:
            return jsonify(
                {
                    "success": False,
                    "promoted": 0,
                    "skipped": [],
                    "summaries_created": 0,
                    "errors": [{"error": "schema_missing", "message": f"Missing discovery_leads columns: {', '.join(missing_columns)}"}],
                }
            ), 500
        for lead_id in lead_ids:
            row = conn.execute(
                """
                SELECT id, youtube_channel_id, channel_title, channel_description,
                       creator_email, status, is_seed
                FROM discovery_leads
                WHERE id = ?
                LIMIT 1
                """,
                [lead_id],
            ).fetchone()
            if not row:
                skipped.append({"id": lead_id, "reason": "not_found"})
                continue
            lead = {
                "id": row[0],
                "youtube_channel_id": str(row[1] or "").strip(),
                "channel_title": str(row[2] or "").strip(),
                "channel_description": str(row[3] or "").strip(),
                "creator_email": str(row[4] or "").strip(),
                "status": str(row[5] or "").strip(),
                "is_seed": bool(row[6]),
            }
            if not lead["creator_email"]:
                skipped.append({"id": lead_id, "reason": "missing_email"})
                continue
            if lead["status"] != "email_enriched":
                skipped.append({"id": lead_id, "reason": "status_not_email_enriched"})
                continue
            if not lead["youtube_channel_id"]:
                skipped.append({"id": lead_id, "reason": "missing_channel_id"})
                continue

            seed_result = _promote_discovery_lead_to_seed(conn, lead, seed_notes="manual seed promotion")
            if not seed_result.get("promoted"):
                skipped.append({"id": lead_id, "reason": str(seed_result.get("reason") or "not_promoted")})
                continue
            if seed_result.get("summary_created"):
                summaries_created += 1
            promoted += 1
        conn.commit()
        return jsonify({"success": True, "promoted": promoted, "skipped": skipped, "summaries_created": summaries_created, "errors": []})
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Discovery seed promotion failed")
        return jsonify(
            {
                "success": False,
                "promoted": promoted,
                "skipped": skipped,
                "summaries_created": summaries_created,
                "errors": [{"error": "seed_promotion_failed", "message": str(exc) or "Seed promotion failed."}],
            }
        ), 500
    finally:
        if conn:
            conn.close()


def _short_promotion_error(exc: Exception) -> str:
    return " ".join(str(exc or "Promotion failed.").strip().split())[:500] or "Promotion failed."


@video_shorts_bp.route("/api/admin/discovery-promote-to-lead", methods=["POST"])
def admin_discovery_promote_to_lead():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"promoted": [], "linked": [], "skipped": []})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    override_blocked_category = payload.get("override_blocked_category") is True
    requested_s1_template = normalize_s1_template(payload.get("s1_template"))
    raw_ids = payload.get("lead_ids") or payload.get("leadIds") or payload.get("ids") or []
    if isinstance(raw_ids, (str, int)):
        raw_ids = [raw_ids]
    lead_ids: List[int] = []
    seen_ids = set()
    for raw_id in raw_ids if isinstance(raw_ids, list) else []:
        try:
            lead_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if lead_id > 0 and lead_id not in seen_ids:
            seen_ids.add(lead_id)
            lead_ids.append(lead_id)
    if not lead_ids:
        return jsonify(
            {
                "success": False,
                "promoted": [],
                "linked": [],
                "skipped": [{"id": None, "reason": "Provide at least one discovery lead id."}],
                "errors": [{"error": "bad_request", "message": "Provide lead_ids."}],
            }
        ), 400
    selected_source_by_lead: Dict[int, str] = {}
    raw_source_map = payload.get("source_video_ids") or payload.get("sourceVideoIds")
    if isinstance(raw_source_map, dict) and raw_source_map:
        for raw_lead_id, raw_video_id in raw_source_map.items():
            try:
                mapped_lead_id = int(raw_lead_id)
            except (TypeError, ValueError):
                continue
            selected_source_by_lead[mapped_lead_id] = str(raw_video_id or "").strip()
    elif len(lead_ids) == 1:
        selected_source_by_lead[lead_ids[0]] = str(payload.get("source_video_id") or payload.get("sourceVideoId") or "").strip()

    queued: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    required_columns = {
        "autopilot_lead_id",
        "promoted_to_autopilot_at",
        "promoted_source_video_id",
        "promotion_error",
        "sweetspot_score",
        "best_source_video_id",
        "best_source_video_minutes",
    }
    conn = get_db()
    queue_count = 0
    try:
        discovery_columns = table_columns(conn, "discovery_leads")
        missing_columns = sorted(required_columns - set(discovery_columns))
        if missing_columns:
            return jsonify(
                {
                    "success": False,
                    "promoted": [],
                    "linked": [],
                    "skipped": [],
                    "errors": [{"error": "schema_missing", "message": f"Missing discovery_leads columns: {', '.join(missing_columns)}"}],
                }
            ), 500

        current_user = getattr(g, "vs_current_user", {}) or {}
        requested_by = str((current_user or {}).get("id") or "admin").strip()
        ensure_discovery_promote_queue_schema(conn)
        blocked_outreach_categories = load_blocked_outreach_categories(conn)
        promotion_blocked_sql = discovery_lead_blocked_sql("discovery_leads")
        for lead_id in lead_ids:
            try:
                row = conn.execute(
                    f"""
                    SELECT id, youtube_channel_id, channel_title, channel_description,
                           subscriber_count, creator_name, creator_email, icp_fit,
                           autopilot_lead_id,
                           {effective_category_sql()} AS category,
                           shorts_last_15d
                    FROM discovery_leads
                    WHERE id = ?
                      AND NOT ({promotion_blocked_sql})
                    LIMIT 1
                    """,
                    [lead_id],
                ).fetchone()
                if not row:
                    skipped.append({"id": lead_id, "reason": "not_found"})
                    continue
                lead = {
                    "id": int(row[0]),
                    "youtube_channel_id": str(row[1] or "").strip(),
                    "channel_title": str(row[2] or "").strip(),
                    "channel_description": str(row[3] or "").strip(),
                    "subscriber_count": row[4],
                    "creator_name": str(row[5] or "").strip(),
                    "creator_email": str(row[6] or "").strip(),
                    "icp_fit": bool(row[7]) if row[7] is not None else None,
                    "autopilot_lead_id": str(row[8] or "").strip(),
                    "category": str(row[9] or "").strip(),
                    "shorts_last_15d": int(row[10]) if row[10] is not None else None,
                }
                if category_is_blocked(lead["category"], blocked_outreach_categories) and not override_blocked_category:
                    skipped.append({
                        "id": lead_id,
                        "reason": "blocked_category_requires_override",
                        "category": lead["category"],
                    })
                    continue
                if not lead["creator_email"]:
                    skipped.append({"id": lead_id, "reason": "missing_email"})
                    continue
                if lead["icp_fit"] is not True:
                    skipped.append({"id": lead_id, "reason": "icp_not_fit"})
                    continue
                if not lead["youtube_channel_id"]:
                    skipped.append({"id": lead_id, "reason": "missing_channel_id"})
                    continue

                existing = conn.execute(
                    """
                    SELECT CAST(id AS VARCHAR), first_video_id
                    FROM autopilot_leads
                    WHERE youtube_channel_id = ?
                    LIMIT 1
                    """,
                    [lead["youtube_channel_id"]],
                ).fetchone()
                if existing:
                    conn.execute(
                        """
                        UPDATE discovery_leads
                        SET autopilot_lead_id = ?,
                            promoted_to_autopilot_at = COALESCE(promoted_to_autopilot_at, CURRENT_TIMESTAMP),
                            promoted_source_video_id = COALESCE(promoted_source_video_id, ?),
                            promotion_error = NULL
                        WHERE id = ?
                        """,
                        [str(existing[0]), existing[1], lead_id],
                    )
                    conn.commit()
                    queued.append(
                        {
                            "id": lead_id,
                            "autopilot_lead_id": str(existing[0]),
                            "status": "done",
                            "reason": "already_a_lead_linked",
                        }
                    )
                    continue

                selected_source_video_id = selected_source_by_lead.get(lead_id) or ""
                request_row = enqueue_discovery_promote_request(
                    conn,
                    discovery_lead_id=lead_id,
                    selected_source_video_id=selected_source_video_id,
                    requested_by=requested_by,
                    s1_template=requested_s1_template,
                    shorts_15d_at_promote=lead["shorts_last_15d"],
                )
                conn.commit()
                queued.append(
                    {
                        "id": lead_id,
                        "request_id": request_row.get("id"),
                        "status": request_row.get("status"),
                        "kind": request_row.get("kind"),
                        "s1_template": request_row.get("s1_template") or (
                            requested_s1_template
                            if requested_s1_template != "shorts_poster" or (lead["shorts_last_15d"] or 0) > 0
                            else "standard"
                        ),
                    }
                )
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                message = _short_promotion_error(exc)
                try:
                    conn.execute("UPDATE discovery_leads SET promotion_error = ? WHERE id = ?", [message, lead_id])
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                current_app.logger.exception("Discovery lead promotion failed id=%s", lead_id)
                skipped.append({"id": lead_id, "reason": "promotion_failed"})
                errors.append({"id": lead_id, "error": "promotion_failed", "message": message})
        queue_count = promote_queue_count(conn)
    finally:
        conn.close()

    return jsonify(
        {
            "success": bool(queued or skipped) and not errors,
            "queued": queued,
            "promoted": [],
            "linked": [],
            "skipped": skipped,
            "errors": errors,
            "queue_count": queue_count,
        }
    )


@video_shorts_bp.route("/api/admin/discovery-promote-status", methods=["GET"])
def admin_discovery_promote_status():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        return jsonify(payload), status
    raw_ids = request.args.get("lead_ids") or request.args.get("ids") or ""
    lead_ids: List[int] = []
    for chunk in str(raw_ids or "").split(","):
        try:
            value = int(chunk.strip())
        except Exception:
            continue
        if value > 0:
            lead_ids.append(value)
    conn = get_db_readonly()
    try:
        payload = load_promote_status_payload(conn, lead_ids)
    finally:
        conn.close()
    return jsonify(payload)


@video_shorts_bp.route("/api/admin/discovery-frame-reviews", methods=["GET"])
def admin_discovery_frame_reviews():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        return jsonify(payload), status
    lead_ids: List[int] = []
    for chunk in str(request.args.get("lead_ids") or request.args.get("ids") or "").split(","):
        try:
            lead_id = int(chunk.strip())
        except (TypeError, ValueError):
            continue
        if lead_id > 0 and lead_id not in lead_ids:
            lead_ids.append(lead_id)
        if len(lead_ids) >= 100:
            break
    from app.video_shorts.services.discovery_frame_review import load_frame_reviews

    conn = get_db_readonly()
    try:
        reviews = load_frame_reviews(conn, lead_ids)
    finally:
        conn.close()
    return jsonify({"success": True, "reviews": {str(key): value for key, value in reviews.items()}})


@video_shorts_bp.route("/api/admin/discovery-frame-review-decision", methods=["POST"])
def admin_discovery_frame_review_decision():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        return jsonify(payload), status
    payload = request.get_json(silent=True) or {}
    try:
        lead_id = int(payload.get("lead_id") or 0)
    except (TypeError, ValueError):
        lead_id = 0
    action = str(payload.get("action") or "").strip().lower()
    if lead_id <= 0 or action not in {"promote", "skip"}:
        return jsonify({"success": False, "error": "Provide a valid lead_id and promote/skip action."}), 400
    from app.video_shorts.services.discovery_frame_review import record_review_decision

    try:
        decision = record_review_decision(lead_id, action)
    except Exception as exc:
        current_app.logger.exception("Could not record discovery frame review decision lead_id=%s", lead_id)
        return jsonify({"success": False, "error": str(exc) or "Decision could not be recorded."}), 500
    return jsonify({"success": True, "decision": decision})


@video_shorts_bp.route("/api/admin/seed-generate-keywords", methods=["POST"])
def admin_seed_generate_keywords():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"generated": 0, "newly_enqueued": 0, "already_present": 0, "keywords": []})
        return jsonify(payload), status

    try:
        result = generate_seed_keywords_into_queue()
        if not result.get("success"):
            return jsonify(result), 404
        return jsonify(result)
    except Exception as exc:
        current_app.logger.exception("Seed keyword queue generation failed")
        return jsonify(
            {
                "success": False,
                "generated": 0,
                "newly_enqueued": 0,
                "already_present": 0,
                "keywords": [],
                "errors": [{"error": "seed_keyword_queue_failed", "message": str(exc) or "Seed keyword generation failed."}],
            }
        ), 500


@video_shorts_bp.route("/api/admin/lead-discovery-enrich-emails", methods=["POST"])
def admin_lead_discovery_enrich_emails():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"results": [], "enriched_count": 0, "channels_sent": 0, "cost_note": ""})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    supplied = (
        payload.get("channels")
        or payload.get("channel_urls")
        or payload.get("channelUrls")
        or payload.get("channel_ids")
        or []
    )
    if isinstance(supplied, (str, dict)):
        supplied = [supplied]

    channel_urls: List[str] = []
    seen = set()
    for item in (supplied if isinstance(supplied, list) else []):
        if isinstance(item, dict):
            raw_value = (
                item.get("channel_url")
                or item.get("channelUrl")
                or item.get("url")
                or item.get("channel_id")
                or item.get("channelId")
            )
        else:
            raw_value = item
        channel_url = _lead_discovery_channel_url(raw_value)
        key = channel_url.rstrip("/")
        if not channel_url or key in seen:
            continue
        seen.add(key)
        channel_urls.append(channel_url)
        if len(channel_urls) >= LEAD_DISCOVERY_EMAIL_ENRICH_LIMIT:
            break

    if not channel_urls:
        return jsonify(
            {
                "success": False,
                "results": [],
                "enriched_count": 0,
                "channels_sent": 0,
                "cost_note": "",
                "errors": [{"error": "bad_request", "message": "Provide channel URLs or channel IDs."}],
            }
        ), 400

    # This endpoint is a direct paid lookup path, so apply the same dynamic
    # category hold as the background queues before invoking Trakk.
    skipped_blocked = []
    conn = get_db()
    try:
        blocked_categories = load_blocked_outreach_categories(conn)
        channel_ids = [url.rstrip("/").rsplit("/", 1)[-1] for url in channel_urls]
        placeholders = ", ".join("?" for _ in channel_ids)
        rows = conn.execute(
            f"""
            SELECT id, youtube_channel_id, {effective_category_sql()} AS category,
                   COALESCE(commercial_or_org, false)
            FROM discovery_leads
            WHERE youtube_channel_id IN ({placeholders})
            """,
            channel_ids,
        ).fetchall()
        blocked_ids = set()
        for row in rows:
            if bool(row[3]) or category_is_blocked(row[2], blocked_categories):
                mark_blocked_enrichment(conn, row[0])
                blocked_ids.add(str(row[1] or "").strip())
                skipped_blocked.append({"channel_id": row[1], "category": row[2], "commercial_or_org": bool(row[3])})
        channel_urls = [
            url for url in channel_urls
            if url.rstrip("/").rsplit("/", 1)[-1] not in blocked_ids
        ]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if not channel_urls:
        return jsonify({
            "success": True,
            "results": [],
            "enriched_count": 0,
            "channels_sent": 0,
            "skipped_blocked_category": skipped_blocked,
            "cost_note": "",
            "errors": [],
        })

    try:
        enrichment = apify_trakk_enrich(channel_urls)
    except Exception as exc:
        current_app.logger.exception("Lead discovery Apify email enrichment failed")
        return jsonify(
            {
                "success": False,
                "results": [],
                "enriched_count": 0,
                "channels_sent": len(channel_urls),
                "cost_note": f"Estimated Apify actor cost: {len(channel_urls)} x $0.005 = ${len(channel_urls) * 0.005:.3f}",
                "errors": [{"error": "apify_enrichment_failed", "message": str(exc) or "Email enrichment failed."}],
            }
        ), 502

    errors = enrichment.get("errors") or []
    return jsonify(
        {
            "success": not errors or bool(enrichment.get("results")),
            "results": enrichment.get("results") or [],
            "enriched_count": int(enrichment.get("enriched_count") or 0),
            "channels_sent": len(channel_urls),
            "skipped_blocked_category": skipped_blocked,
            "cost_note": f"Estimated Apify actor cost: {len(channel_urls)} x $0.005 = ${len(channel_urls) * 0.005:.3f}",
            "errors": errors,
        }
    )


@video_shorts_bp.route("/api/admin/discovery-source-video-candidates", methods=["POST"])
def admin_discovery_source_video_candidates():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"lead": {}, "auto_pick": None, "candidates": []})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    lead_id = _coerce_int_param(payload.get("lead_id"), 0, minimum=0, maximum=2_147_483_647)
    if not lead_id:
        return jsonify({"success": False, "lead": {}, "auto_pick": None, "candidates": [], "errors": [{"error": "bad_request", "message": "lead_id is required."}]}), 400

    conn = None
    try:
        conn = get_db_readonly()
        row = conn.execute(
            """
            SELECT id, youtube_channel_id, channel_title, creator_email, icp_fit, autopilot_lead_id
            FROM discovery_leads
            WHERE id = ?
            LIMIT 1
            """,
            [lead_id],
        ).fetchone()
    finally:
        if conn:
            conn.close()
    if not row:
        return jsonify({"success": False, "lead": {}, "auto_pick": None, "candidates": [], "errors": [{"error": "not_found", "message": "Discovery lead not found."}]}), 404
    lead = {
        "id": int(row[0]),
        "youtube_channel_id": str(row[1] or "").strip(),
        "channel_title": str(row[2] or "").strip(),
        "creator_email": str(row[3] or "").strip(),
        "icp_fit": bool(row[4]) if row[4] is not None else None,
        "autopilot_lead_id": str(row[5] or "").strip(),
    }
    if not lead["youtube_channel_id"]:
        return jsonify({"success": False, "lead": lead, "auto_pick": None, "candidates": [], "errors": [{"error": "missing_channel_id", "message": "This lead has no YouTube channel id."}]}), 400
    try:
        source_options = select_source_video_candidates_for_channel(lead["youtube_channel_id"])
        return jsonify({"success": True, "lead": lead, **source_options, "errors": []})
    except Exception as exc:
        current_app.logger.exception("Discovery source video candidates failed lead_id=%s", lead_id)
        return jsonify({"success": False, "lead": lead, "auto_pick": None, "candidates": [], "errors": [{"error": "source_candidates_failed", "message": str(exc) or "Could not load source videos."}]}), 500


@video_shorts_bp.route("/api/admin/discovery-enrich-emails", methods=["POST"])
def admin_discovery_enrich_emails():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"enqueued": False, "job_id": None, "batch_size": 0, "pending_count": 0})
        return jsonify(payload), status

    current_user = getattr(g, "vs_current_user", None) or {}
    payload = request.get_json(silent=True) or {}
    batch_size = _coerce_int_param(payload.get("batch_size"), 5, minimum=1, maximum=20)

    conn = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        required_columns = {
            "enrichment_attempted_at",
            "email_enriched_at",
            "email_enrichment_error",
            "email_validation_scope",
            "has_hidden_email",
            "protected_email_status",
        }
        missing = sorted(required_columns - set(columns))
        if missing:
            return jsonify(
                {
                    "success": False,
                    "enqueued": False,
                    "job_id": None,
                    "batch_size": batch_size,
                    "pending_count": 0,
                    "errors": [{"error": "schema_missing", "message": f"Missing discovery_leads columns: {', '.join(missing)}"}],
                }
            ), 500
        pending_row = conn.execute(
            """
            SELECT COUNT(*)
            FROM discovery_leads
            WHERE status IN ('icp_qualified', 'email_failed')
              AND COALESCE(creator_email, '') = ''
              AND COALESCE(autopilot_lead_id, '') = ''
              AND NOT EXISTS (
                  SELECT 1
                  FROM autopilot_leads al
                  WHERE al.youtube_channel_id = discovery_leads.youtube_channel_id
              )
            """
        ).fetchone()
        pending_count = int((pending_row[0] if pending_row else 0) or 0)
    finally:
        if conn:
            conn.close()

    enqueue_result = enqueue_worker_job(
        user_id=str(current_user.get("id") or "admin"),
        job_type=JOB_TYPE_ENRICH_DISCOVERY_EMAILS,
        payload={"batch_size": batch_size},
        input_hash=f"discovery-email-enrich:{uuid4()}",
        max_attempts=3,
        priority=20,
    )
    job = enqueue_result.get("job") or {}
    return jsonify(
        {
            "success": True,
            "enqueued": True,
            "job_id": job.get("id"),
            "batch_size": batch_size,
            "pending_count": pending_count,
            "cost_note": f"Batch of {batch_size}; estimated Apify actor cost: {batch_size} x $0.005 = ${batch_size * 0.005:.3f}",
            "errors": [],
        }
    )


@video_shorts_bp.route("/api/admin/discovery-dismiss-lead", methods=["POST"])
def admin_discovery_dismiss_lead():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    lead_id = _coerce_int_param(payload.get("lead_id"), 0, minimum=0, maximum=2_147_483_647)
    if not lead_id:
        return jsonify({"success": False, "errors": [{"error": "bad_request", "message": "lead_id is required."}]}), 400

    conn = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        if "dismissed_at" not in columns:
            return jsonify(
                {
                    "success": False,
                    "errors": [{"error": "schema_missing", "message": "Missing discovery_leads.dismissed_at. Run the manual ALTER first."}],
                }
            ), 500
        row = conn.execute(
            """
            UPDATE discovery_leads
            SET status = 'dismissed',
                dismissed_at = CURRENT_TIMESTAMP,
                last_seen_at = CURRENT_TIMESTAMP
            WHERE id = ?
            RETURNING id, youtube_channel_id, channel_title, status, dismissed_at
            """,
            [lead_id],
        ).fetchone()
        if not row:
            conn.rollback()
            return jsonify({"success": False, "errors": [{"error": "not_found", "message": "Discovery lead not found."}]}), 404
        conn.commit()
        return jsonify(
            {
                "success": True,
                "lead": {
                    "id": row[0],
                    "youtube_channel_id": str(row[1] or ""),
                    "channel_title": str(row[2] or ""),
                    "status": str(row[3] or "dismissed"),
                    "dismissed_at": str(row[4] or ""),
                },
                "errors": [],
            }
        )
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Discovery lead dismiss failed lead_id=%s", lead_id)
        return jsonify({"success": False, "errors": [{"error": "dismiss_failed", "message": str(exc) or "Dismiss failed."}]}), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/discovery-restore-lead", methods=["POST"])
def admin_discovery_restore_lead():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    lead_id = _coerce_int_param(payload.get("lead_id"), 0, minimum=0, maximum=2_147_483_647)
    if not lead_id:
        return jsonify({"success": False, "errors": [{"error": "bad_request", "message": "lead_id is required."}]}), 400

    conn = None
    try:
        conn = get_db()
        columns = table_columns(conn, "discovery_leads")
        if "dismissed_at" not in columns:
            return jsonify(
                {
                    "success": False,
                    "errors": [{"error": "schema_missing", "message": "Missing discovery_leads.dismissed_at. Run the manual ALTER first."}],
                }
            ), 500
        existing = conn.execute(
            """
            SELECT creator_email, icp_fit
            FROM discovery_leads
            WHERE id = ?
            LIMIT 1
            """,
            [lead_id],
        ).fetchone()
        if not existing:
            return jsonify({"success": False, "errors": [{"error": "not_found", "message": "Discovery lead not found."}]}), 404
        icp_value = existing[1]
        icp_true = icp_value is True or str(icp_value).strip().lower() in {"1", "t", "true", "yes"}
        icp_false = icp_value is False or str(icp_value).strip().lower() in {"0", "f", "false", "no"}
        if str(existing[0] or "").strip():
            restore_status = "email_enriched"
        elif icp_true:
            restore_status = "icp_qualified"
        elif icp_false:
            restore_status = "disqualified"
        else:
            restore_status = "discovered"
        row = conn.execute(
            """
            UPDATE discovery_leads
            SET status = ?,
                dismissed_at = NULL,
                last_seen_at = CURRENT_TIMESTAMP
            WHERE id = ?
            RETURNING id, youtube_channel_id, channel_title, status
            """,
            [restore_status, lead_id],
        ).fetchone()
        conn.commit()
        return jsonify(
            {
                "success": True,
                "lead": {
                    "id": row[0],
                    "youtube_channel_id": str(row[1] or ""),
                    "channel_title": str(row[2] or ""),
                    "status": str(row[3] or restore_status),
                },
                "errors": [],
            }
        )
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Discovery lead restore failed lead_id=%s", lead_id)
        return jsonify({"success": False, "errors": [{"error": "restore_failed", "message": str(exc) or "Restore failed."}]}), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/discovery-automation/toggle", methods=["POST"])
def admin_discovery_automation_toggle():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"control": {}})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    try:
        from app.video_shorts.services.discovery_automation import update_discovery_automation_control

        control = update_discovery_automation_control(
            {
                "enabled": bool(payload.get("enabled")),
                "paused_reason": payload.get("paused_reason") or "",
            }
        )
        return jsonify({"success": True, "control": control, "errors": []})
    except Exception as exc:
        current_app.logger.exception("Discovery automation toggle failed")
        return jsonify({"success": False, "control": {}, "errors": [{"error": "automation_toggle_failed", "message": str(exc)}]}), 500


@video_shorts_bp.route("/api/admin/discovery-automation/caps", methods=["POST"])
def admin_discovery_automation_caps():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"control": {}})
        return jsonify(payload), status

    payload = request.get_json(silent=True) or {}
    try:
        from app.video_shorts.services.discovery_automation import update_discovery_automation_control

        control = update_discovery_automation_control(
            {
                "runs_per_day": payload.get("runs_per_day"),
                "offpeak_hours_pt": payload.get("offpeak_hours_pt"),
                "max_keywords_per_cycle": payload.get("max_keywords_per_cycle"),
                "max_results_per_keyword": payload.get("max_results_per_keyword"),
                "max_channels_enriched_per_cycle": payload.get("max_channels_enriched_per_cycle"),
                "max_trakk_per_cycle": payload.get("max_trakk_per_cycle"),
                "max_trakk_per_day": payload.get("max_trakk_per_day"),
                "discovery_auto_keywords_enabled": payload.get("discovery_auto_keywords_enabled"),
            }
        )
        return jsonify({"success": True, "control": control, "errors": []})
    except Exception as exc:
        current_app.logger.exception("Discovery automation caps update failed")
        return jsonify({"success": False, "control": {}, "errors": [{"error": "automation_caps_failed", "message": str(exc)}]}), 500


@video_shorts_bp.route("/api/admin/discovery-automation/run-now", methods=["POST"])
def admin_discovery_automation_run_now():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"run_id": None, "result": {}})
        return jsonify(payload), status

    try:
        from app.video_shorts.services.discovery_automation import run_discovery_automation_cycle

        result = run_discovery_automation_cycle(manual=True, require_enabled=False)
        return jsonify({"success": bool(result.get("success")), **result, "errors": [] if result.get("success") else [{"error": "automation_run_failed", "message": result.get("error") or result.get("reason") or "Run did not complete."}]})
    except Exception as exc:
        current_app.logger.exception("Discovery automation run-now failed")
        return jsonify({"success": False, "run_id": None, "result": {}, "errors": [{"error": "automation_run_failed", "message": str(exc)}]}), 500


@video_shorts_bp.route("/api/admin/lead-discovery-seed-keywords", methods=["POST"])
def admin_lead_discovery_seed_keywords():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify(
            {
                "success": False,
                "seed_channels_used": 0,
                "seed_read_calls": 0,
                "keywords": [],
                "errors": [{"error": "unauthorized", "message": "Admin session required."}],
            }
        ), 401
    if (current_user.get("role") or "").strip().lower() != "admin":
        return jsonify(
            {
                "success": False,
                "seed_channels_used": 0,
                "seed_read_calls": 0,
                "keywords": [],
                "errors": [{"error": "forbidden", "message": "Admin access required."}],
            }
        ), 403

    try:
        seeds = _load_emailed_seed_channels(LEAD_DISCOVERY_SEED_CHANNEL_LIMIT)
        hydrated, seed_read_calls = _hydrate_seed_channel_context(seeds)
        if not hydrated:
            return jsonify(
                {
                    "success": False,
                    "seed_channels_used": 0,
                    "seed_read_calls": seed_read_calls,
                    "keywords": [],
                    "errors": [{"error": "no_seed_channels", "message": "No emailed seed channels were found."}],
                }
            ), 404
        keywords = _generate_keywords_from_seed_context(hydrated)
        return jsonify(
            {
                "success": True,
                "seed_channels_used": len(hydrated),
                "seed_read_calls": seed_read_calls,
                "keywords": keywords,
                "errors": [],
            }
        )
    except YoutubeApiError as exc:
        env_message = _youtube_env_error_message(exc)
        message = env_message or str(exc) or "YouTube API request failed."
        return jsonify(
            {
                "success": False,
                "seed_channels_used": 0,
                "seed_read_calls": 0,
                "keywords": [],
                "errors": [{"error": "youtube_api_error", "message": message}],
            }
        ), 500 if env_message else 502
    except Exception as exc:
        current_app.logger.exception("Lead discovery seed keyword generation failed")
        return jsonify(
            {
                "success": False,
                "seed_channels_used": 0,
                "seed_read_calls": 0,
                "keywords": [],
                "errors": [{"error": "seed_keyword_generation_failed", "message": str(exc) or "Seed keyword generation failed."}],
            }
        ), 500


@video_shorts_bp.route("/api/admin/seed-backfill-descriptions", methods=["POST"])
def admin_seed_backfill_descriptions():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"updated_count": 0, "read_calls": 0})
        return jsonify(payload), status

    conn = None
    try:
        conn = get_db()
        seeds = _load_emailed_seed_sources(conn)
        channel_ids = sorted({seed["channel_id"] for seed in seeds if seed.get("channel_id")})
        if not channel_ids:
            return jsonify({"success": True, "updated_count": 0, "read_calls": 0, "errors": []})

        descriptions: Dict[str, str] = {}
        read_calls = 0
        for i in range(0, len(channel_ids), 50):
            chunk = channel_ids[i : i + 50]
            payload = _youtube_get_json(
                "channels",
                {"part": "snippet", "id": ",".join(chunk)},
                timeout=10,
            )
            read_calls += 1
            for item in payload.get("items") or []:
                channel_id = str(item.get("id") or "").strip()
                snippet = item.get("snippet") or {}
                description = str(snippet.get("description") or "").strip()
                if channel_id and description:
                    descriptions[channel_id] = description

        updated_count = 0
        for channel_id, description in descriptions.items():
            result = conn.execute(
                """
                UPDATE youtube_channels
                SET channel_description = ?
                WHERE youtube_channel_id = ?
                  AND COALESCE(channel_description, '') <> ?
                """,
                [description, channel_id, description],
            )
            try:
                updated_count += max(0, int(result.rowcount or 0))
            except Exception:
                updated_count += 1
        conn.commit()
        return jsonify(
            {
                "success": True,
                "updated_count": updated_count,
                "read_calls": read_calls,
                "seed_channels": len(channel_ids),
                "errors": [],
            }
        )
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Seed channel description backfill failed")
        return jsonify(
            {
                "success": False,
                "updated_count": 0,
                "read_calls": 0,
                "errors": [{"error": "seed_backfill_failed", "message": str(exc) or "Backfill failed."}],
            }
        ), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/seed-build-profile", methods=["POST"])
def admin_seed_build_profile():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"seed_used": 0, "summaries_created": 0, "keywords": [], "profile_text": "", "seed_source_video_titles": []})
        return jsonify(payload), status

    conn = None
    try:
        conn = get_db()
        seeds = [seed for seed in _load_emailed_seed_sources(conn) if seed.get("source_video_id") and seed.get("transcript_text")]
        if not seeds:
            return jsonify(
                {
                    "success": False,
                    "seed_used": 0,
                    "summaries_created": 0,
                    "keywords": [],
                    "profile_text": "",
                    "seed_source_video_titles": [],
                    "errors": [{"error": "no_seed_transcripts", "message": "No emailed seed transcripts were found."}],
                }
            ), 404

        summaries_created = 0
        profile_items: List[Dict[str, Any]] = []
        for seed in seeds:
            existing = conn.execute(
                """
                SELECT transcript_summary
                FROM seed_channel_profiles
                WHERE channel_id = ?
                LIMIT 1
                """,
                [seed["channel_id"]],
            ).fetchone()
            summary = str((existing or [None])[0] or "").strip()
            if not summary:
                summary = _summarize_seed_transcript(seed)
                summaries_created += 1
                if existing:
                    conn.execute(
                        """
                        UPDATE seed_channel_profiles
                        SET source_video_id = ?, transcript_summary = ?
                        WHERE channel_id = ?
                        """,
                        [seed["source_video_id"], summary, seed["channel_id"]],
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO seed_channel_profiles (
                            channel_id, source_video_id, transcript_summary, created_at
                        )
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        """,
                        [seed["channel_id"], seed["source_video_id"], summary],
                    )
            profile_items.append(
                {
                    "channel_id": seed["channel_id"],
                    "channel_name": seed.get("channel_name") or "",
                    "channel_description": seed.get("channel_description") or "",
                    "source_video_title": seed.get("source_video_title") or "",
                    "transcript_summary": summary,
                }
            )

        source_video_titles = [
            str(item.get("source_video_title") or "").strip()
            for item in profile_items
            if str(item.get("source_video_title") or "").strip()
        ]
        keywords = _generate_seed_search_keywords(profile_items)
        existing_profile = conn.execute("SELECT profile_text FROM icp_profile WHERE id = 1").fetchone()
        profile_text = str((existing_profile or [None])[0] or "").strip()
        if not profile_text:
            profile = _generate_seed_icp_profile(profile_items)
            profile_text = profile["profile_text"]
        if existing_profile:
            conn.execute(
                """
                UPDATE icp_profile
                SET profile_text = ?, keywords_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = 1
                """,
                [profile_text, json.dumps(keywords, ensure_ascii=False)],
            )
        else:
            conn.execute(
                """
                INSERT INTO icp_profile (id, profile_text, keywords_json, updated_at)
                VALUES (1, ?, ?, CURRENT_TIMESTAMP)
                """,
                [profile_text, json.dumps(keywords, ensure_ascii=False)],
            )
        conn.commit()
        return jsonify(
            {
                "success": True,
                "seed_used": len(profile_items),
                "summaries_created": summaries_created,
                "keywords": keywords,
                "profile_text": profile_text,
                "seed_source_video_titles": source_video_titles,
                "errors": [],
            }
        )
    except Exception as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Seed ICP profile build failed")
        return jsonify(
            {
                "success": False,
                "seed_used": 0,
                "summaries_created": 0,
                "keywords": [],
                "profile_text": "",
                "seed_source_video_titles": [],
                "errors": [{"error": "seed_profile_failed", "message": str(exc) or "Seed profile build failed."}],
            }
        ), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/seed-icp-profile", methods=["GET", "POST"])
def admin_seed_icp_profile():
    auth_error = _admin_json_auth_error()
    if auth_error:
        payload, status = auth_error
        payload.update({"keywords": [], "profile_text": ""})
        return jsonify(payload), status
    conn = None
    try:
        conn = get_db_readonly()
        row = conn.execute(
            """
            SELECT profile_text, keywords_json, updated_at
            FROM icp_profile
            WHERE id = 1
            LIMIT 1
            """
        ).fetchone()
        if not row:
            return jsonify(
                {
                    "success": False,
                    "keywords": [],
                    "profile_text": "",
                    "errors": [{"error": "profile_missing", "message": "ICP profile has not been built yet."}],
                }
            ), 404
        try:
            keywords = _normalize_discovery_keywords(json.loads(row[1] or "[]"))[:15]
        except Exception:
            keywords = _normalize_discovery_keywords(row[1])[:15]
        updated_at = row[2]
        return jsonify(
            {
                "success": True,
                "keywords": keywords,
                "profile_text": str(row[0] or ""),
                "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at or ""),
                "errors": [],
            }
        )
    except Exception as exc:
        current_app.logger.exception("Seed ICP profile load failed")
        return jsonify(
            {
                "success": False,
                "keywords": [],
                "profile_text": "",
                "errors": [{"error": "profile_load_failed", "message": str(exc) or "Profile load failed."}],
            }
        ), 500
    finally:
        if conn:
            conn.close()


@video_shorts_bp.route("/api/admin/add-youtube-video", methods=["POST"])
def admin_add_youtube_video():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return _json_error("unauthorized", "Admin session required.", 401)
    if (current_user.get("role") or "").strip().lower() != "admin":
        return _json_error("forbidden", "Admin access required.", 403)

    is_browser_form = not request.is_json
    payload = request.get_json(silent=True) if request.is_json else request.form
    payload = payload or {}
    raw_url = str(payload.get("url") or "").strip()
    if not raw_url:
        return _json_error("invalid_url", "Request body must include a YouTube video url.", 400)

    brand_id = str(current_brand_id() or "").strip() or None
    if not brand_id:
        return _json_error("no_active_brand", "No active brand is selected for this session.", 400)

    video_id = extract_video_id(raw_url)
    if not video_id or len(video_id) != 11:
        return _json_error("invalid_url", "Unsupported or invalid YouTube video URL.", 400)

    canonical_url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        meta = fetch_video_metadata(video_id)
    except YoutubeApiError as exc:
        env_message = _youtube_env_error_message(exc)
        if env_message:
            return _json_error("server_config", env_message, 500)
        message = str(exc or "").strip() or "YouTube API request failed."
        return _json_error("youtube_api_error", message, 502)

    resolved_channel_key = str(meta.get("channel_id") or "").strip()
    if not resolved_channel_key:
        return _json_error("channel_not_found", "Channel could not be resolved from video metadata.", 404)

    manual_creator_name_present = bool(str(payload.get("creator_name") or "").strip())
    manual_creator_email_present = bool(str(payload.get("creator_email") or "").strip())
    try:
        subscriber_map = fetch_channel_subscriber_counts([resolved_channel_key])
    except YoutubeApiError as exc:
        env_message = _youtube_env_error_message(exc)
        if env_message:
            return _json_error("server_config", env_message, 500)
        message = str(exc or "").strip() or "YouTube API request failed."
        return _json_error("youtube_api_error", message, 502)
    subscriber_info = subscriber_map.get(resolved_channel_key) or {}
    try:
        subscriber_count = int(subscriber_info.get("subscriber_count"))
    except (TypeError, ValueError):
        subscriber_count = None
    channel_title = (
        subscriber_info.get("channel_title")
        or meta.get("channel_title")
        or None
    )
    channel_description = subscriber_info.get("channel_description")
    if channel_description:
        meta["channel_description"] = channel_description
    if channel_title and not meta.get("channel_title"):
        meta["channel_title"] = channel_title
    fallback_creator_name = _resolve_auto_creator_name(
        channel_description,
        meta.get("description"),
        channel_title,
    )
    fallback_creator_email = _resolve_auto_creator_email(
        channel_description,
        meta.get("description"),
    )
    creator_name = (
        _normalize_manual_creator_name(payload.get("creator_name"), channel_title)
        if manual_creator_name_present
        else fallback_creator_name
    )
    creator_email = (
        _normalize_manual_creator_email(payload.get("creator_email"))
        if manual_creator_email_present
        else fallback_creator_email
    )

    conn = None
    try:
        conn = get_db()
        current_brand = _resolve_brand_local_uploads_channel(conn, brand_id)
        if not current_brand:
            return _json_error("no_local_uploads_channel", "No active Local uploads channel exists for the active brand.", 400)

        lead = create_autopilot_lead_from_video(
            conn,
            meta=meta,
            video_id=video_id,
            canonical_url=canonical_url,
            creator_name=creator_name,
            creator_email=creator_email,
            subscriber_count=subscriber_count,
            discovery_owner_user_id=current_brand["owner_user_id"],
            discovery_brand_id=brand_id,
        )
        conn.commit()
        if not lead["already_exists"]:
            from app.video_shorts.routes import generation as generation_routes

            generation_routes.apply_autopilot_design_to_video(
                owner_user_id=str(lead["owner_user_id"]),
                brand_id=str(lead["brand_id"]),
                video_pk=int(lead["video_pk"]),
                force=True,
            )
        response = {
            "ok": True,
            "lead_id": lead["lead_id"],
            "video_id": lead["video_pk"],
            "youtube_video_id": lead["video_id"],
            "channel_id": lead["channel_id"],
            "brand_id": lead["brand_id"],
            "owner_user_id": lead["owner_user_id"],
            "creator_name": lead["creator_name"],
            "creator_email": lead["creator_email"],
            "subscriber_count": lead["subscriber_count"],
            "discovery_only": lead["discovery_only"],
            "title": meta.get("title") or canonical_url,
            "already_exists": lead["already_exists"],
            "updated": False,
        }
        if is_browser_form:
            if lead["discovery_only"]:
                flash("Discovery lead added. Add an email before provisioning its customer account.", "info")
            else:
                flash("Autopilot lead provisioned and its source video was added to that lead's brand.", "success")
            return redirect(url_for("video_shorts_bp.admin_leads"))
        return jsonify(response)

        # The legacy current-brand insertion path remains below temporarily for
        # reference while this endpoint is migrated; it is unreachable.
        local_bucket_channel_id = current_brand["channel_id"]
        owner_user_id = current_brand["owner_user_id"]

        if _video_already_in_bucket(conn, video_id, local_bucket_channel_id):
            existing_local = conn.execute(
                """
                SELECT id
                FROM youtube_videos
                WHERE video_id = ?
                  AND (channel_id = ? OR local_bucket_channel_id = ?)
                LIMIT 1
                """,
                [video_id, local_bucket_channel_id, local_bucket_channel_id],
            ).fetchone()
            row = conn.execute(
                """
                SELECT id, channel_id, brand_id, title, creator_name, creator_email
                FROM youtube_videos
                WHERE id = ?
                LIMIT 1
                """,
                [existing_local[0]],
            ).fetchone()
            updated = False
            resolved_creator_name = row[4] if row else None
            resolved_creator_email = row[5] if row else None
            if row:
                updated = _update_existing_creator_fields(
                    conn,
                    row[0],
                    creator_name=creator_name if manual_creator_name_present else _CREATOR_FIELD_UNSET,
                    creator_email=creator_email if manual_creator_email_present else _CREATOR_FIELD_UNSET,
                )
                if updated:
                    conn.commit()
                    resolved_creator_name = creator_name if manual_creator_name_present else resolved_creator_name
                    resolved_creator_email = creator_email if manual_creator_email_present else resolved_creator_email
            return jsonify(
                {
                    "ok": True,
                    "video_id": _coerce_video_pk(row[0] if row else existing_local[0]),
                    "youtube_video_id": video_id,
                    "channel_id": str((row[1] if row else meta.get("channel_id")) or "").strip() or None,
                    "brand_id": str((row[2] if row else brand_id) or "").strip() or brand_id,
                    "creator_name": resolved_creator_name,
                    "creator_email": resolved_creator_email,
                    "title": (row[3] if row else meta.get("title")),
                    "already_exists": True,
                    "updated": updated,
                }
            )

        try:
            resolved_channel_id = _get_or_create_real_youtube_channel(
                conn,
                meta,
                owner_user_id,
                brand_id,
            )
        except Exception:
            current_app.logger.exception(
                "Failed to resolve or create real YouTube channel for admin add endpoint video_id=%s",
                video_id,
            )
            return _json_error("server_error", "Failed to resolve the creator channel.", 500)
        if resolved_channel_id is None:
            return _json_error("channel_not_found", "Creator channel could not be resolved.", 404)

        existing = conn.execute(
            """
            SELECT id, owner_user_id, brand_id, local_bucket_channel_id, channel_id, title, creator_name, creator_email
            FROM youtube_videos
            WHERE video_id = ?
            LIMIT 1
            """,
            [video_id],
        ).fetchone()
        if existing:
            existing_owner_user_id = str(existing[1] or "").strip() or None
            existing_brand_id = str(existing[2] or "").strip() or None
            existing_local_bucket_channel_id = existing[3]
            same_scope = existing_owner_user_id == owner_user_id and existing_brand_id == brand_id
            if same_scope and existing_local_bucket_channel_id != local_bucket_channel_id:
                conn.execute(
                    """
                    UPDATE youtube_videos
                    SET local_bucket_channel_id = ?,
                        creator_name = COALESCE(creator_name, ?),
                        creator_email = COALESCE(creator_email, ?)
                    WHERE id = ?
                    """,
                    [local_bucket_channel_id, creator_name, creator_email, existing[0]],
                )
                updated = _update_existing_creator_fields(
                    conn,
                    existing[0],
                    creator_name=creator_name if manual_creator_name_present else _CREATOR_FIELD_UNSET,
                    creator_email=creator_email if manual_creator_email_present else _CREATOR_FIELD_UNSET,
                )
                conn.commit()
                return jsonify(
                    {
                        "ok": True,
                        "video_id": _coerce_video_pk(existing[0]),
                        "youtube_video_id": video_id,
                        "channel_id": str(existing[4] or "").strip() or resolved_channel_id,
                        "brand_id": brand_id,
                        "creator_name": creator_name if manual_creator_name_present else (existing[6] or creator_name),
                        "creator_email": creator_email if manual_creator_email_present else (existing[7] or creator_email),
                        "title": existing[5] or meta.get("title"),
                        "already_exists": True,
                        "updated": updated,
                    }
                )
            updated = _update_existing_creator_fields(
                conn,
                existing[0],
                creator_name=creator_name if manual_creator_name_present else _CREATOR_FIELD_UNSET,
                creator_email=creator_email if manual_creator_email_present else _CREATOR_FIELD_UNSET,
            )
            if updated:
                conn.commit()
            return jsonify(
                {
                    "ok": True,
                    "video_id": _coerce_video_pk(existing[0]),
                    "youtube_video_id": video_id,
                    "channel_id": str(existing[4] or "").strip() or resolved_channel_id,
                    "brand_id": existing_brand_id or brand_id,
                    "creator_name": creator_name if manual_creator_name_present else (existing[6] or creator_name),
                    "creator_email": creator_email if manual_creator_email_present else (existing[7] or creator_email),
                    "title": existing[5] or meta.get("title"),
                    "already_exists": True,
                    "updated": updated,
                }
            )

        conn.execute(
            """
            INSERT INTO youtube_videos
                (channel_id, video_id, title, published_at, thumbnail_url, fetch_transcript,
                 duration_seconds, view_count, like_count, comment_count, video_url, local_bucket_channel_id,
                 owner_user_id, brand_id, download_status, subtitle_style, creator_name, creator_email)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                resolved_channel_id,
                video_id,
                meta.get("title") or canonical_url,
                meta.get("published_at"),
                meta.get("thumbnail_url"),
                False,
                meta.get("duration_seconds"),
                meta.get("view_count"),
                meta.get("like_count"),
                meta.get("comment_count"),
                canonical_url,
                local_bucket_channel_id,
                owner_user_id,
                brand_id,
                "pending",
                "karaoke",
                creator_name,
                creator_email,
            ],
        )
        inserted = conn.execute(
            """
            SELECT id
            FROM youtube_videos
            WHERE video_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            [video_id],
        ).fetchone()
        conn.commit()
        return jsonify(
            {
                "ok": True,
                "video_id": _coerce_video_pk(inserted[0] if inserted else None),
                "youtube_video_id": video_id,
                "channel_id": resolved_channel_id,
                "brand_id": brand_id,
                "creator_name": creator_name,
                "creator_email": creator_email,
                "title": meta.get("title") or canonical_url,
                "already_exists": False,
                "updated": False,
            }
        )
    except AutopilotLeadSchemaUnavailable as exc:
        if conn is not None:
            conn.rollback()
        if is_browser_form:
            flash(str(exc), "warning")
            return redirect(url_for("video_shorts_bp.admin_leads"))
        return _json_error("autopilot_leads_unavailable", str(exc), 503)
    except ValueError as exc:
        if conn is not None:
            conn.rollback()
        if is_browser_form:
            flash(str(exc), "warning")
            return redirect(url_for("video_shorts_bp.admin_leads"))
        return _json_error("lead_not_created", str(exc), 400)
    except RuntimeError as exc:
        message = str(exc or "").strip()
        return _json_error("server_config", message or "Database is not configured.", 500)
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        current_app.logger.exception("Unexpected error in admin add YouTube video endpoint")
        return _json_error("server_error", "Unexpected server error.", 500)
    finally:
        if conn is not None:
            conn.close()


@video_shorts_bp.route("/api/caption-tasks", methods=["GET"])
def caption_tasks():
    if not _check_caption_token(request):
        return jsonify({"error": "forbidden"}), 403

    try:
        limit = int(request.args.get("limit", "20"))
    except Exception:
        limit = 20

    conn = get_db_readonly()
    rows = conn.execute(
        """
        SELECT id, video_id, title AS video_title, video_url
        FROM youtube_videos
        WHERE fetch_transcript = TRUE
          AND lower(transcript_status) = 'pending'
        ORDER BY published_at DESC
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    cols = [d[0] for d in conn.description]
    tasks = [dict(zip(cols, r)) for r in rows]
    conn.close()
    return jsonify({"tasks": tasks})


@video_shorts_bp.route("/api/usage", methods=["GET"])
def usage_api():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"error": "unauthorized"}), 401
    try:
        payload = get_usage_snapshot(current_user["id"])
        if str(current_user.get("service_mode") or "").strip().lower() == "autopilot":
            payload["autopilot"] = _autopilot_usage_summary(current_user)
        return jsonify(payload)
    except Exception as exc:
        logger.exception(
            "usage_api_failed method=%s route=%s user_id=%s",
            request.method,
            request.path,
            current_user.get("id"),
        )
        return jsonify({"error": str(exc)}), 500


def _autopilot_usage_summary(current_user: dict) -> dict:
    """Mark Autopilot sessions so customer usage UI stays hidden."""
    return {"enabled": True}


@video_shorts_bp.route("/api/autopilot/upgrade-request", methods=["POST"])
def autopilot_upgrade_request_api():
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"error": "unauthorized"}), 401
    if str(current_user.get("service_mode") or "").strip().lower() != "autopilot":
        return jsonify({"error": "not_found"}), 404

    payload = request.get_json(silent=True) or {}
    try:
        requested_tier = int(payload.get("tier"))
    except (TypeError, ValueError):
        return jsonify({"error": "Choose a valid autopilot tier."}), 400
    if requested_tier not in {15, 30, 45, 60}:
        return jsonify({"error": "Choose a valid autopilot tier."}), 400

    try:
        current_tier = int(current_user.get("service_tier") or 15)
    except (TypeError, ValueError):
        current_tier = 15
    user_email = str(current_user.get("email") or current_user.get("username") or "").strip()
    track_event(
        current_user["id"],
        "autopilot_tier_upgrade_requested",
        metadata={
            "current_tier": current_tier,
            "requested_tier": requested_tier,
            "email": user_email,
        },
    )
    try:
        send_autopilot_upgrade_request_email(
            user_email=user_email or "(missing)",
            current_tier=current_tier,
            requested_tier=requested_tier,
        )
    except Exception:
        current_app.logger.exception(
            "Could not send autopilot upgrade request notification user_id=%s", current_user["id"]
        )
    return jsonify({"ok": True, "message": "Your upgrade request has been sent to Minti."})


@video_shorts_bp.route("/api/jobs/<job_id>", methods=["GET"])
def render_job_status_api(job_id: str):
    current_user = getattr(g, "vs_current_user", None)
    if not current_user:
        return jsonify({"error": "unauthorized"}), 401
    try:
        job = get_job(job_id, user_id=str(current_user["id"]))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    if not job:
        return jsonify({"error": "not_found"}), 404
    payload = job.get("payload") or {}
    video_pk = payload.get("video_pk")
    if video_pk:
        conn = get_db_readonly()
        try:
            active_video = conn.execute(
                "SELECT 1 FROM youtube_videos WHERE id = ? AND deleted_at IS NULL",
                [video_pk],
            ).fetchone()
        finally:
            conn.close()
        if not active_video:
            return jsonify({"error": "not_found"}), 404
    if job.get("type") == "render_short":
        from app.video_shorts.services.tenant_media import current_scope
        _, brand = current_scope()
        if str((job.get("payload") or {}).get("brand_id") or "") != str(brand or ""):
            return jsonify({"error": "not_found"}), 404
    error_text = str(job.get("error") or "").strip()
    error_code = None
    lowered_error = error_text.lower()
    if "export limit reached" in lowered_error or "monthly export limit reached" in lowered_error:
        error_code = "export_limit_reached"
    media_payload = {}
    if str(job.get("status") or "").lower() == "done":
        try:
            from app.video_shorts.routes import generation as generation_routes

            media_payload = generation_routes.render_job_media_payload(job)
        except Exception:
            current_app.logger.debug("Could not include render job media payload job_id=%s", job_id, exc_info=True)
    return jsonify(
        {
            "id": job["id"],
            "status": job["status"],
            "priority": job["priority"],
            "created_at": job["created_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "result": job.get("result"),
            "media": media_payload,
            "error": job.get("error"),
            "error_code": error_code,
            "queue_position": job.get("queue_position"),
        }
    )


@video_shorts_bp.route("/api/client-error", methods=["POST"])
def client_error_api():
    content_length = int(request.content_length or 0)
    if content_length > CLIENT_ERROR_MAX_BODY_BYTES:
        return ("", 204)

    key_parts = [
        current_event_user_id(),
        request.headers.get("X-Forwarded-For", ""),
        request.remote_addr or "",
    ]
    allowed, _retry_after = check_rate_limits("client-error", key_parts, CLIENT_ERROR_RATE_LIMITS)
    if not allowed:
        return ("", 204)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return ("", 204)

    error_type = str(payload.get("error_type") or "").strip().lower()
    if not error_type:
        return ("", 204)

    capture_client_error(
        error_type=error_type,
        message=payload.get("message"),
        source=payload.get("source") or payload.get("page"),
        user_agent=request.headers.get("User-Agent"),
    )
    return ("", 204)


@video_shorts_bp.route("/api/caption-result", methods=["POST"])
def caption_result():
    if not _check_caption_token(request):
        return jsonify({"error": "forbidden"}), 403

    data = request.get_json(silent=True) or {}
    video_db_id = data.get("video_db_id")
    caption_text = (data.get("caption_text") or "").strip()
    lang = (data.get("lang") or "en").strip()
    segments = data.get("segments")

    if not video_db_id or not caption_text:
        return jsonify({"error": "missing fields"}), 400

    segments_json = None
    whisper_segments_json = None
    if isinstance(segments, list):
        try:
            normalized = _normalize_segments_for_use(segments)
            whisper_segments_json = json.dumps(normalized, ensure_ascii=False)
            segments_json = whisper_segments_json
        except Exception:
            segments_json = None
            whisper_segments_json = None

    conn = get_db()
    _ensure_video_crop_schema(conn)
    _ensure_transcript_schema(conn)
    ensure_postgres_youtube_transcripts_id_default(conn)
    try:
        row = conn.execute(
            "SELECT video_id, owner_user_id, duration_seconds, title, brand_id FROM youtube_videos WHERE id = ?",
            [video_db_id],
        ).fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "video not found"}), 404
        video_id = row[0]
        owner_user_id = row[1]
        duration_seconds = row[2]
        video_title = row[3]
        brand_id = row[4]
        event_video_id, should_emit_transcript_completed = prepare_transcript_completed_transition(
            conn,
            video_pk=video_db_id,
        )

        conn.execute(
            """
            INSERT INTO youtube_transcripts (video_id, full_text, segments_json, whisper_segments_json)
            VALUES (?, ?, ?, ?)
            """,
            [video_id, caption_text, segments_json, whisper_segments_json],
        )

        conn.execute(
            """
            UPDATE youtube_videos
            SET transcript_status = 'done',
                fetch_transcript = FALSE,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [video_db_id],
        )
        conn.commit()
        conn.close()
        if should_emit_transcript_completed and owner_user_id:
            track_event(
                str(owner_user_id),
                "transcript_completed",
                video_id=event_video_id or video_id,
                status="completed",
            )
            try:
                from app.video_shorts.routes import generation

                generation.enqueue_auto_suggest_render_job_after_transcript(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=video_db_id,
                    video_id=video_id,
                    ingest_source="",
                )
            except Exception:
                current_app.logger.exception(
                    "Failed to enqueue suggestions-only workflow for caption result video_db_id=%s",
                    video_db_id,
                )
        if owner_user_id:
            minutes = _duration_minutes(duration_seconds)
            if minutes > 0:
                try:
                    add_transcription_minutes(
                        str(owner_user_id),
                        minutes,
                        video_id=video_id,
                        video_title=video_title,
                    )
                except Exception:
                    current_app.logger.exception(
                        "Failed to meter caption worker transcription usage for video_db_id=%s",
                        video_db_id,
                    )
        return jsonify({"ok": True}), 200
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return jsonify({"error": str(e)}), 500


@video_shorts_bp.route("/api/caption-status", methods=["POST"])
def caption_status():
    """
    Worker can report non-success states (e.g., no transcript available or an error)
    so the same video does not keep re-appearing in the queue.
    """
    if not _check_caption_token(request):
        return jsonify({"error": "forbidden"}), 403

    data = request.get_json(silent=True) or {}
    video_db_id = data.get("video_db_id")
    status = (data.get("status") or "").strip().lower()
    if not video_db_id or not status:
        return jsonify({"error": "missing fields"}), 400

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM youtube_videos WHERE id = ?",
            [video_db_id],
        ).fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "video not found"}), 404

        conn.execute(
            """
            UPDATE youtube_videos
            SET transcript_status = ?,
                fetch_transcript = FALSE,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [status, video_db_id],
        )
        conn.commit()
        conn.close()
        return jsonify({"ok": True}), 200
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return jsonify({"error": str(e)}), 500


@video_shorts_bp.route("/api/download-status", methods=["POST"])
def download_status():
    """
    Allow a local downloader to mark the video as downloaded (or failed) on the central DB.
    This mirrors how transcript workers report status so local/remote stay in sync.
    """
    if not _check_caption_token(request):
        return jsonify({"error": "forbidden"}), 403

    data = request.get_json(silent=True) or {}
    video_db_id = data.get("video_db_id")
    status = (data.get("status") or "").strip().lower()
    source_key = str(data.get("source_key") or "").strip().lstrip("/")
    if not video_db_id or not status:
        return jsonify({"error": "missing fields"}), 400
    if status == "downloaded" and not source_key:
        return jsonify({"error": "missing source_key"}), 400

    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT id, video_id, owner_user_id, brand_id, duration_seconds
            FROM youtube_videos
            WHERE id = ?
            """,
            [video_db_id],
        ).fetchone()
        if not row:
            conn.close()
            return jsonify({"error": "video not found"}), 404
        owner_user_id = str(row[2] or "").strip()
        brand_id = str(row[3] or "").strip()
        if status == "downloaded" and (not owner_user_id or not brand_id):
            conn.close()
            return jsonify({"error": "video scope missing"}), 409
        if status == "downloaded":
            video_id = str(row[1] or "").strip()
            expected_prefix = f"videos/{video_id}."
            if not video_id or not source_key.startswith(expected_prefix) or "/" in source_key[len("videos/") :]:
                conn.close()
                return jsonify({"error": "source_key mismatch"}), 400

        conn.execute(
            """
            UPDATE youtube_videos
            SET download_status = ?,
                video_url = CASE WHEN ? = 'downloaded' THEN ? ELSE video_url END,
                downloaded_at = CASE WHEN ? = 'downloaded' THEN CURRENT_TIMESTAMP ELSE NULL END,
                last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ? AND owner_user_id = ? AND brand_id = ?
            """,
            [
                status,
                status,
                f"s3://{source_key}",
                status,
                video_db_id,
                owner_user_id,
                brand_id,
            ],
        )
        conn.commit()
        conn.close()
        preview_result = None
        if status == "downloaded":
            try:
                preview_result = enqueue_preview_frame_job(
                    owner_user_id=owner_user_id,
                    brand_id=brand_id,
                    video_pk=int(row[0]),
                    source_key=source_key,
                    duration_seconds=row[4],
                )
            except Exception as preview_exc:
                current_app.logger.warning(
                    "preview enqueue skipped after download callback video_db_id=%s key=%s error=%s",
                    video_db_id,
                    source_key,
                    preview_exc,
                )
                preview_result = {"kind": "error", "error": str(preview_exc)}
        return jsonify({"ok": True, "preview": preview_result}), 200
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        return jsonify({"error": str(e)}), 500


@video_shorts_bp.route("/api/download-tasks", methods=["GET"])
def download_tasks():
    """
    Provide a queue for downloader workers based on download_status='pending'.
    """
    if not _check_caption_token(request):
        return jsonify({"error": "forbidden"}), 403

    try:
        limit = int(request.args.get("limit", "20"))
    except Exception:
        limit = 20

    conn = get_db_readonly()
    rows = conn.execute(
        """
        SELECT
          yv.id,
          yv.channel_id,
          ch.channel_name,
          yv.video_id,
          yv.title AS video_title,
          yv.video_url,
          yv.owner_user_id,
          yv.brand_id,
          yv.duration_seconds,
          yv.download_status
        FROM youtube_videos yv
        LEFT JOIN youtube_channels ch ON ch.channel_id = yv.channel_id
        WHERE lower(coalesce(yv.download_status,'')) = 'pending'
        ORDER BY yv.published_at DESC
        LIMIT ?
        """,
        [limit],
    ).fetchall()
    cols = [d[0] for d in conn.description]
    tasks = [dict(zip(cols, r)) for r in rows]
    conn.close()
    return jsonify({"tasks": tasks})
