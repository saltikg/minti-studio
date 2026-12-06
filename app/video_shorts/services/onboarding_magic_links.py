from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from flask import current_app, has_request_context, request, url_for
from werkzeug.routing import BuildError

from app.video_shorts.services.db import (
    ensure_onboarding_magic_links_schema,
    get_db,
)
from app.video_shorts.services.trial_copy import (
    DEFAULT_SHARE_TRIAL_DAYS,
    normalize_trial_days,
)

ONBOARDING_MAGIC_LINK_TTL_DAYS = 14
ONBOARDING_MAGIC_LINK_PLAN_ID = "plan_10gb"
ONBOARDING_MAGIC_LINK_SESSION_DAYS = 60
YOUTUBE_CONNECT_TOKEN_TTL_HOURS = 72
YOUTUBE_CONNECT_TOKEN_PURPOSE = "youtube_connect"
YOUTUBE_CONNECT_TOKEN_LANDING = "youtube_connect"


def normalize_outreach_language(value: str | None, *, default: str = "EN") -> str:
    normalized = str(value or "").strip().upper()
    if normalized not in {"TR", "EN"}:
        return default
    return normalized


def generate_onboarding_magic_token() -> str:
    return secrets.token_urlsafe(32)


def hash_onboarding_magic_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def onboarding_magic_token_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=ONBOARDING_MAGIC_LINK_TTL_DAYS)


def build_onboarding_magic_link_url(token: str) -> str:
    base_url = ""
    if has_request_context():
        base_url = request.url_root.rstrip("/")
    if not base_url:
        base_url = (current_app.config.get("BASE_URL") or "").rstrip("/")
    if base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://") :]
    return f"{base_url}/onboard/{token}"


def build_youtube_connect_token_url(token: str) -> str:
    if has_request_context():
        try:
            return url_for(
                "video_shorts_bp.redeem_youtube_connect_token",
                token=token,
                _external=True,
                _scheme="https",
            )
        except BuildError:
            current_app.logger.debug(
                "Falling back to configured YouTube-connect route",
                exc_info=True,
            )
    base_url = ""
    if has_request_context():
        base_url = request.url_root.rstrip("/")
    if not base_url:
        base_url = (current_app.config.get("BASE_URL") or "").rstrip("/")
    if base_url.startswith("http://"):
        base_url = "https://" + base_url[len("http://") :]
    return f"{base_url}/video_shorts/autopilot-connect/{token}"


def mint_youtube_connect_token(
    *,
    autopilot_lead_id: str,
    user_id: str,
    conn=None,
) -> Dict[str, Any]:
    """Mint a 72-hour, single-use bearer token bound to one lead and user."""
    clean_lead_id = str(autopilot_lead_id or "").strip()
    clean_user_id = str(user_id or "").strip()
    if not clean_lead_id or not clean_user_id:
        raise ValueError("autopilot_lead_id and user_id are required")
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    raw_token = generate_onboarding_magic_token()
    token_hash = hash_onboarding_magic_token(raw_token)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=YOUTUBE_CONNECT_TOKEN_TTL_HOURS)
    try:
        ensure_onboarding_magic_links_schema(conn)
        binding = conn.execute(
            """
            SELECT
                COALESCE(NULLIF(u.email, ''), NULLIF(u.username, ''), ''),
                COALESCE(NULLIF(l.recipient_name, ''), NULLIF(l.creator_name, ''), NULLIF(u.name, ''), '')
            FROM autopilot_leads l
            JOIN shorts_users u ON CAST(u.id AS VARCHAR) = CAST(l.user_id AS VARCHAR)
            WHERE CAST(l.id AS VARCHAR) = ?
              AND CAST(u.id AS VARCHAR) = ?
            LIMIT 1
            """,
            [clean_lead_id, clean_user_id],
        ).fetchone()
        if not binding or not str(binding[0] or "").strip():
            raise ValueError("lead_user_binding_not_found")
        conn.execute(
            """
            INSERT INTO onboarding_magic_links (
                token_hash,
                recipient_email,
                recipient_name,
                user_id,
                autopilot_lead_id,
                purpose,
                landing,
                expires_at,
                used_at,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, now())
            """,
            [
                token_hash,
                str(binding[0]).strip().lower(),
                str(binding[1] or "").strip() or None,
                clean_user_id,
                clean_lead_id,
                YOUTUBE_CONNECT_TOKEN_PURPOSE,
                YOUTUBE_CONNECT_TOKEN_LANDING,
                expires_at.replace(tzinfo=None),
            ],
        )
        if own_conn:
            conn.commit()
    except Exception:
        if own_conn:
            conn.rollback()
        raise
    finally:
        if own_conn and conn is not None:
            conn.close()
    return {
        "token": raw_token,
        "token_hash": token_hash,
        "url": build_youtube_connect_token_url(raw_token),
        "expires_at": expires_at,
        "user_id": clean_user_id,
        "autopilot_lead_id": clean_lead_id,
        "purpose": YOUTUBE_CONNECT_TOKEN_PURPOSE,
        "landing": YOUTUBE_CONNECT_TOKEN_LANDING,
    }


def mint_onboarding_magic_link(
    *,
    recipient_email: str,
    recipient_name: str = "",
    share_link_id: Optional[int] = None,
    share_link_token: str = "",
    language: str | None = None,
    trial_days: Any = DEFAULT_SHARE_TRIAL_DAYS,
    conn=None,
) -> Dict[str, Any]:
    normalized_email = str(recipient_email or "").strip().lower()
    if not normalized_email:
        raise ValueError("recipient_email is required")
    normalized_language = normalize_outreach_language(language, default="EN")
    normalized_trial_days = normalize_trial_days(trial_days)
    raw_token = generate_onboarding_magic_token()
    token_hash = hash_onboarding_magic_token(raw_token)
    expires_at = onboarding_magic_token_expiry()
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    try:
        ensure_onboarding_magic_links_schema(conn)
        conn.execute(
            """
            INSERT INTO onboarding_magic_links (
                token_hash,
                recipient_email,
                recipient_name,
                share_link_id,
                share_link_token,
                language,
                trial_days,
                expires_at,
                used_at,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, now())
            """,
            [
                token_hash,
                normalized_email,
                str(recipient_name or "").strip() or None,
                share_link_id,
                str(share_link_token or "").strip() or None,
                normalized_language,
                normalized_trial_days,
                expires_at,
            ],
        )
        if own_conn:
            conn.commit()
    finally:
        if own_conn and conn is not None:
            conn.close()
    return {
        "token": raw_token,
        "token_hash": token_hash,
        "url": build_onboarding_magic_link_url(raw_token),
        "expires_at": expires_at,
        "recipient_email": normalized_email,
        "recipient_name": str(recipient_name or "").strip(),
        "share_link_id": share_link_id,
        "share_link_token": str(share_link_token or "").strip() or None,
        "language": normalized_language,
        "trial_days": normalized_trial_days,
    }
