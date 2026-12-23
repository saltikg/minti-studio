import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path

from flask import abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from google_auth_oauthlib.flow import Flow
from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from typing import Optional
import duckdb
from urllib.parse import urlencode, urlparse
from uuid import uuid4

from app.video_shorts import video_shorts_bp
from app.video_shorts.config import (
    DEFAULT_USER_STORAGE_LIMIT,
    DEFAULT_USER_PLAN_ID,
    GOOGLE_OAUTH_CLIENT_ID,
    GOOGLE_OAUTH_CLIENT_SECRET,
    GOOGLE_OAUTH_REDIRECT_URI,
    GOOGLE_OAUTH_SCOPES,
    SIGNUP_ALIAS_ALLOWLIST,
    SIGNUPS_ENABLED,
    SHORTS_OVERVIEW_STATS_TTL_MINUTES,
    SHORTS_OVERVIEW_STATS_MAX_VIDEOS,
    SHORTS_OVERVIEW_QUOTA_COOLDOWN_HOURS,
    _env_bool,
)
from app.video_shorts.services.db import (
    ensure_auth_user_schema,
    ensure_onboarding_magic_links_schema,
    ensure_storage_user_schema,
    ensure_user_events_schema,
    get_db,
    get_db_readonly,
    table_columns,
)
from app.video_shorts.services.free_tool_analytics import is_actual_admin_request, is_internal_request
from app.video_shorts.services.client_ga4 import (
    client_ga4_events_enabled,
    pop_client_ga4_events,
    queue_client_ga4_event,
)
from app.video_shorts.services.brands import (
    _slugify_brand_name,
    current_brand_id,
    create_brand as create_brand_record,
    ensure_brand_for_user,
    ensure_brand_schema,
    list_user_brands,
    load_brand_context,
    set_active_brand_for_user,
    set_default_brand_for_user,
)
from app.video_shorts.services.guest_objects import guest_storage_keys_for_user
from app.video_shorts.services.storage import remove_guest_tag_from_keys
from app.video_shorts.services.shorts_overview_quota import get_shorts_overview_quota_state
from app.video_shorts.services.usage_metering import (
    USAGE_TABLE,
    ensure_usage_metering_schema,
    get_usage_snapshot,
    get_usage_snapshot_readonly,
)
from app.video_shorts.services.email_verification import (
    build_password_reset_url,
    can_resend_verification,
    can_send_password_reset,
    generate_email_verification_token,
    hash_email_verification_token,
    send_autopilot_customer_admin_email,
    send_autopilot_customer_confirmation_email,
    password_reset_token_expiry,
    send_membership_activated_emails,
    send_verification_email,
    send_password_reset_email,
    send_contact_email,
    verification_token_expiry,
)
from app.video_shorts.services.auth_protection import (
    RateLimitRule,
    check_rate_limits,
    turnstile_enabled,
    turnstile_site_key,
    verify_turnstile_token,
)
from app.video_shorts.services.billing import (
    load_billing_user_state,
    normalize_pricing_offer,
    user_has_managed_subscription,
)
from app.video_shorts.pricing_catalog import (
    DEFAULT_AUTOPILOT_OFFER,
    get_autopilot_plans,
    get_diy_plans,
)
from app.video_shorts.services.onboarding_magic_links import (
    ONBOARDING_MAGIC_LINK_PLAN_ID,
    YOUTUBE_CONNECT_TOKEN_LANDING,
    YOUTUBE_CONNECT_TOKEN_PURPOSE,
    hash_onboarding_magic_token,
    normalize_outreach_language,
)
from app.video_shorts.services.user_events import track_event
from app.video_shorts.services.user_activity import (
    load_activity_user_context,
    record_authenticated_activity,
    record_successful_login,
)
from app.video_shorts.services.export_resolution import export_quality_label, resolve_export_resolution
from app.video_shorts.services.free_tool_analytics import (
    attribution_metadata as free_tool_attribution_metadata,
    track_free_tool_event,
)
from app.video_shorts.services.free_tool_pending import (
    pending_free_tool_landing_path,
    persist_pending_free_tool_video,
    sync_pending_free_tool_video_after_auth,
)
from app.video_shorts.services.feature_flags import tiktok_enabled
from app.video_shorts.services.autopilot_leads import (
    autopilot_leads_table_ready,
    ensure_converted_autopilot_lead_for_activation,
)
from app.video_shorts.services.youtube_oauth import (
    build_oauth_flow,
    get_channel_identity_from_credentials,
    granted_scopes_from_flow,
    YouTubeTokenStoreError,
    has_refresh_token,
    is_reauth_required,
    store_refresh_token,
)
from app.video_shorts.services.social_oauth_state import (
    OAuthStateError,
    consume_oauth_state,
    oauth_state_exists,
)
from app.video_shorts.services.timezones import DEFAULT_TIME_ZONE, TIMEZONE_LABELS, TIMEZONE_OPTIONS
from src.trends.instagram_tokens import get_instagram_credentials

logger = logging.getLogger(__name__)

COMMON_WEAK_PASSWORDS = {
    "12345678",
    "123456789",
    "1234567890",
    "00000000",
    "11111111",
    "22222222",
    "33333333",
    "44444444",
    "55555555",
    "66666666",
    "77777777",
    "88888888",
    "99999999",
    "password",
    "password1",
    "passw0rd",
    "qwerty",
    "qwertyui",
    "qwerty123",
    "letmein",
    "letmein1",
    "welcome1",
    "admin123",
    "iloveyou",
    "abc12345",
    "asdfghjk",
    "abcdefgh",
}


def _free_tool_claim_metadata(**metadata):
    merged = {key: value for key, value in metadata.items() if value not in ("", None)}
    merged.update(free_tool_attribution_metadata())
    return merged
AUTOPILOT_SERVICE_TIERS = {15, 30, 45, 60}
SELF_SERVE_PLAN_IDS = {"plan_free", "plan_2gb", "plan_10gb"}
SERVICE_MODE_VALUES = {"autopilot", "self"}
AUTH_EMAIL_SESSION_KEY = "vs_auth_email"

LOGIN_RATE_LIMITS = [RateLimitRule(limit=5, window_seconds=60)]
REGISTER_RATE_LIMITS = [RateLimitRule(limit=5, window_seconds=60)]
REGISTER_SUCCESS_LIMIT_PER_IP = 3
FORGOT_PASSWORD_RATE_LIMITS = [RateLimitRule(limit=1, window_seconds=60), RateLimitRule(limit=5, window_seconds=3600)]
RESEND_VERIFICATION_RATE_LIMITS = [RateLimitRule(limit=1, window_seconds=60), RateLimitRule(limit=5, window_seconds=3600)]
RESET_PASSWORD_RATE_LIMITS = [RateLimitRule(limit=5, window_seconds=3600)]
CONTACT_RATE_LIMITS = [RateLimitRule(limit=3, window_seconds=60), RateLimitRule(limit=10, window_seconds=3600)]


def _remember_auth_email(value: object) -> str:
    email = _normalize_auth_email(value or "")
    if email:
        session[AUTH_EMAIL_SESSION_KEY] = email
        session.modified = True
    return email


def _remember_legacy_email_query_and_redirect(endpoint: str):
    email = _normalize_auth_email(request.args.get("email") or "")
    if not email:
        return None
    _remember_auth_email(email)
    safe_args = request.args.to_dict(flat=True)
    safe_args.pop("email", None)
    return redirect(url_for(endpoint, **safe_args))


def _format_size_bytes(num: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024:
            return f"{num:.2f} {unit}"
        num /= 1024
    return f"{num:.2f} PB"


def _current_user():
    if hasattr(g, "vs_current_user"):
        return g.vs_current_user
    user_id = session.get("vs_user_id")
    if not user_id:
        g.vs_current_user = None
        return None
    # These columns are runtime prerequisites initialized by
    # initialize_runtime_schema() before the app starts serving requests.
    select_sql = """
        SELECT
          CAST(id AS VARCHAR),
          username,
          name,
          email,
          plan_id,
          custom_limit_bytes,
          role,
          time_zone,
          COALESCE(email_verified, FALSE),
          COALESCE(onboarding_dismissed, FALSE),
          service_mode,
          service_tier,
          pending_service_intent,
          pending_service_tier,
          COALESCE(is_guest, FALSE),
          guest_created_at,
          guest_ip_hash,
          COALESCE(guest_render_count, 0),
          COALESCE(guest_video_count, 0),
          pricing_offer,
          COALESCE(NULLIF(password_hash, ''), '') <> '' AS has_password,
          COALESCE(NULLIF(google_sub, ''), '') <> '' AS has_google_login
        FROM shorts_users
        WHERE id = ?
        """
    try:
        conn = get_db_readonly()
    except Exception as exc:
        logger.warning("Video shorts auth DB unavailable while loading session user: %s", exc)
        g.vs_current_user = None
        return None
    try:
        row = conn.execute(select_sql, [user_id]).fetchone()
    except Exception as exc:
        conn.close()
        logger.warning("Video shorts auth lookup failed while loading session user: %s", exc)
        g.vs_current_user = None
        return None
    else:
        conn.close()
    if not row:
        session.pop("vs_user_id", None)
        g.vs_current_user = None
        return None
    guest_values = row[14:19]
    g.vs_current_user = {
        "id": row[0],
        "username": row[1],
        "name": row[2],
        "email": row[3],
        "plan_id": row[4],
        "custom_limit_bytes": row[5],
        "role": row[6] or "member",
        "time_zone": row[7] or DEFAULT_TIME_ZONE,
        "email_verified": bool(row[8]) if len(row) > 8 else False,
        "onboarding_dismissed": bool(row[9]),
        "service_mode": str(row[10] or "").strip().lower() if row[10] else "",
        "service_tier": int(row[11]) if row[11] is not None else None,
        "pending_service_intent": str(row[12] or "").strip().lower() if row[12] else "",
        "pending_service_tier": int(row[13]) if row[13] is not None else None,
        "is_guest": bool(guest_values[0]),
        "guest_created_at": guest_values[1],
        "guest_ip_hash": guest_values[2],
        "guest_render_count": int(guest_values[3] or 0),
        "guest_video_count": int(guest_values[4] or 0),
        "pricing_offer": str(row[19] or "").strip().lower() if len(row) > 19 else "",
        "has_password": bool(row[20]) if len(row) > 20 else False,
        "has_google_login": bool(row[21]) if len(row) > 21 else False,
    }
    return g.vs_current_user


def _mask_email_address(email: str) -> str:
    value = (email or "").strip()
    if "@" not in value:
        return value
    local, domain = value.split("@", 1)
    if len(local) <= 2:
        local_masked = local[:1] + "•"
    else:
        local_masked = local[:2] + ("•" * max(1, len(local) - 2))
    return f"{local_masked}@{domain}"


def _normalize_auth_email(value: str) -> str:
    return (value or "").strip().lower()


def _normalize_service_intent(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in SERVICE_MODE_VALUES else ""


def _normalize_service_tier(value: object) -> Optional[int]:
    try:
        tier = int(value)
    except (TypeError, ValueError):
        return None
    return tier if tier in AUTOPILOT_SERVICE_TIERS else None


def _normalize_self_serve_plan(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in SELF_SERVE_PLAN_IDS else ""


def _stash_auth_choice(*, intent: str = "", tier: Optional[int] = None, plan_id: str = "", offer: str = "") -> None:
    normalized_intent = _normalize_service_intent(intent)
    normalized_tier = _normalize_service_tier(tier) if normalized_intent == "autopilot" else None
    normalized_plan = _normalize_self_serve_plan(plan_id)
    normalized_offer = normalize_pricing_offer(offer) if normalized_intent == "autopilot" else ""
    if normalized_intent:
        session["vs_pending_service_intent"] = normalized_intent
    else:
        session.pop("vs_pending_service_intent", None)
    if normalized_tier is not None:
        session["vs_pending_service_tier"] = normalized_tier
    else:
        session.pop("vs_pending_service_tier", None)
    if normalized_plan:
        session["vs_pending_plan_id"] = normalized_plan
    else:
        session.pop("vs_pending_plan_id", None)
    if normalized_offer:
        session["vs_pending_pricing_offer"] = normalized_offer
    else:
        session.pop("vs_pending_pricing_offer", None)


def _current_auth_choice(*, include_request_values: bool = False) -> dict[str, object]:
    request_values = request.values if include_request_values else request.args
    intent = _normalize_service_intent(request_values.get("intent"))
    if not intent:
        intent = _normalize_service_intent(session.get("vs_pending_service_intent"))
    tier = _normalize_service_tier(request_values.get("tier"))
    if tier is None:
        tier = _normalize_service_tier(session.get("vs_pending_service_tier"))
    plan_id = _normalize_self_serve_plan(request_values.get("plan"))
    if not plan_id:
        plan_id = _normalize_self_serve_plan(session.get("vs_pending_plan_id"))
    if intent != "autopilot":
        tier = None
    offer = normalize_pricing_offer(request_values.get("offer"))
    if not offer:
        offer = normalize_pricing_offer(session.get("vs_pending_pricing_offer"))
    if intent != "autopilot":
        offer = ""
    return {
        "intent": intent,
        "tier": tier,
        "plan_id": plan_id,
        "offer": offer,
    }


def _build_auth_route_kwargs(*, include_next: bool = False) -> dict[str, object]:
    choice = _current_auth_choice()
    route_kwargs: dict[str, object] = {}
    if choice["intent"]:
        route_kwargs["intent"] = choice["intent"]
    if choice["tier"] is not None:
        route_kwargs["tier"] = choice["tier"]
    if choice["plan_id"]:
        route_kwargs["plan"] = choice["plan_id"]
    if choice["offer"]:
        route_kwargs["offer"] = choice["offer"]
    if include_next:
        route_kwargs.update(_guest_resume_route_kwargs(request.args, include_next=True))
        if not route_kwargs.get("next") and not route_kwargs.get("action") and not route_kwargs.get("clip"):
            pending_landing = pending_free_tool_landing_path()
            if pending_landing:
                route_kwargs["next"] = pending_landing
    return route_kwargs


def _persist_pending_service_choice(
    conn,
    *,
    user_id: str,
    intent: str = "",
    tier: Optional[int] = None,
) -> None:
    normalized_intent = _normalize_service_intent(intent)
    normalized_tier = _normalize_service_tier(tier) if normalized_intent == "autopilot" else None
    if not normalized_intent:
        return
    conn.execute(
        """
        UPDATE shorts_users
        SET pending_service_intent = ?,
            pending_service_tier = ?,
            updated_at = now()
        WHERE CAST(id AS VARCHAR) = ?
          AND COALESCE(service_mode, '') = ''
        """,
        [normalized_intent, normalized_tier, str(user_id)],
    )


def _clear_pending_service_choice() -> None:
    session.pop("vs_pending_service_intent", None)
    session.pop("vs_pending_service_tier", None)
    session.pop("vs_pending_plan_id", None)
    session.pop("vs_pending_pricing_offer", None)


def apply_service_mode(
    target_user_id: str,
    service_mode: str,
    *,
    onboarding_autopilot_lead_id: str = "",
    activation_source: str = "first_login_modal",
    initiated_by_admin: bool = False,
    send_customer_emails: bool = True,
    youtube_already_connected: bool = False,
    only_if_not_active: bool = False,
    current_user_context: Optional[dict] = None,
) -> dict[str, object]:
    normalized_mode = _normalize_service_intent(service_mode)
    if normalized_mode not in SERVICE_MODE_VALUES:
        raise ValueError("invalid_service_mode")

    clean_user_id = str(target_user_id or "").strip()
    if not clean_user_id:
        raise ValueError("target_user_id_required")

    service_tier = None
    clean_onboarding_lead_id = str(onboarding_autopilot_lead_id or "").strip()
    clean_activation_source = str(activation_source or "").strip().lower()
    conn = get_db()
    chosen_at_label = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    confirmation_language = "EN"
    confirmation_set_password_url = ""
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        ensure_brand_schema(conn)
        ensure_onboarding_magic_links_schema(conn)
        account_row = conn.execute(
            """
            SELECT
              password_hash,
              COALESCE(oml.language, 'EN') AS onboarding_language,
              COALESCE(NULLIF(u.email, ''), NULLIF(u.username, ''), '') AS user_email,
              COALESCE(NULLIF(u.name, ''), NULLIF(u.username, ''), '') AS user_name,
              u.pending_service_tier
            FROM shorts_users u
            LEFT JOIN LATERAL (
                SELECT language
                FROM onboarding_magic_links
                WHERE CAST(user_id AS VARCHAR) = CAST(u.id AS VARCHAR)
                ORDER BY used_at DESC NULLS LAST, created_at DESC NULLS LAST, id DESC
                LIMIT 1
            ) oml ON TRUE
            WHERE CAST(u.id AS VARCHAR) = ?
            LIMIT 1
            """,
            [clean_user_id],
        ).fetchone()
        if not account_row:
            raise ValueError("target_user_not_found")
        is_passwordless_user = not bool(account_row[0])
        confirmation_language = normalize_outreach_language(account_row[1], default="EN")
        user_email = str(account_row[2] or "").strip()
        user_name = str(account_row[3] or "").strip()
        pending_service_tier = _normalize_service_tier(account_row[4])
        service_tier = (pending_service_tier or 15) if normalized_mode == "autopilot" else None
        update_result = conn.execute(
            """
            UPDATE shorts_users
            SET service_mode = ?,
                service_tier = ?,
                pricing_offer = CASE
                    WHEN NULLIF(trim(COALESCE(pricing_offer, '')), '') IS NULL THEN ?
                    ELSE pricing_offer
                END,
                service_mode_chosen_at = now(),
                pending_service_intent = NULL,
                pending_service_tier = NULL,
                updated_at = now()
            WHERE CAST(id AS VARCHAR) = ?
              AND (? = FALSE OR lower(COALESCE(service_mode, '')) <> lower(?))
            RETURNING CAST(id AS VARCHAR)
            """,
            [
                normalized_mode,
                service_tier,
                DEFAULT_AUTOPILOT_OFFER if normalized_mode == "autopilot" else None,
                clean_user_id,
                bool(only_if_not_active),
                normalized_mode,
            ],
        )
        updated_row = update_result.fetchone()
        if only_if_not_active and not updated_row:
            conn.commit()
            return {
                "ok": True,
                "service_mode": normalized_mode,
                "service_tier": service_tier,
                "activation_applied": False,
            }
        if normalized_mode == "autopilot" and autopilot_leads_table_ready(conn):
            if clean_onboarding_lead_id:
                conn.execute(
                    """
                    UPDATE autopilot_leads
                    SET converted_at = COALESCE(converted_at, now())
                    WHERE CAST(id AS VARCHAR) = ?
                      AND CAST(user_id AS VARCHAR) = ?
                    """,
                    [clean_onboarding_lead_id, clean_user_id],
                )
            else:
                # Direct/admin autopilot activations predate lead-bound share links.
                conn.execute(
                    """
                    UPDATE autopilot_leads
                    SET converted_at = COALESCE(converted_at, now())
                    WHERE CAST(user_id AS VARCHAR) = ?
                    """,
                    [clean_user_id],
                )
                ensure_converted_autopilot_lead_for_activation(
                    conn,
                    user_id=clean_user_id,
                    user_email=user_email,
                    user_name=user_name,
                    source=clean_activation_source or ("admin_service_mode" if initiated_by_admin else "first_login_modal"),
                )
            if is_passwordless_user:
                reset_token, _expires_at = _create_password_reset_token_for_user(conn, user_id=clean_user_id)
                confirmation_set_password_url = build_password_reset_url(reset_token)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    if isinstance(current_user_context, dict) and str(current_user_context.get("id") or "") == clean_user_id:
        current_user_context["service_mode"] = normalized_mode
        current_user_context["service_tier"] = service_tier
        if normalized_mode == "autopilot" and not current_user_context.get("pricing_offer"):
            current_user_context["pricing_offer"] = DEFAULT_AUTOPILOT_OFFER
        current_user_context["pending_service_intent"] = ""
        current_user_context["pending_service_tier"] = None

    if normalized_mode == "autopilot":
        try:
            send_autopilot_customer_admin_email(
                user_email=user_email or "(missing)",
                monthly_shorts=service_tier or 15,
                chosen_at=chosen_at_label,
                source=clean_activation_source or (
                    "admin_service_mode" if initiated_by_admin else "first_login_modal"
                ),
            )
        except Exception:
            logger.exception("Autopilot customer admin notification failed for user_id=%s", clean_user_id)
        if send_customer_emails and user_email:
            try:
                send_autopilot_customer_confirmation_email(
                    to_email=user_email,
                    recipient_name=user_name,
                    language=confirmation_language,
                    set_password_url=confirmation_set_password_url,
                    youtube_connected=youtube_already_connected,
                )
            except Exception:
                logger.exception("Autopilot customer confirmation email failed for user_id=%s", clean_user_id)

    return {
        "ok": True,
        "service_mode": normalized_mode,
        "service_tier": service_tier,
        "activation_applied": True,
    }


def _pending_yes_lead_for_youtube_activation(conn, *, user_id: str, brand_id: str = ""):
    """Return an unconverted pending Autopilot lead.

    YouTube OAuth is the lead's activation consent. The legacy function name is
    retained because the admin connect-link flow imports it.
    """
    brand_clause = "AND CAST(l.brand_id AS VARCHAR) = ?" if str(brand_id or "").strip() else ""
    params = [str(user_id)]
    if brand_clause:
        params.append(str(brand_id).strip())
    return conn.execute(
        f"""
        SELECT CAST(l.id AS VARCHAR), CAST(l.brand_id AS VARCHAR)
        FROM shorts_users u
        JOIN autopilot_leads l ON CAST(l.user_id AS VARCHAR) = CAST(u.id AS VARCHAR)
        WHERE CAST(u.id AS VARCHAR) = ?
          {brand_clause}
          AND lower(COALESCE(u.pending_service_intent, '')) = 'autopilot'
          AND lower(COALESCE(u.service_mode, '')) <> 'autopilot'
          AND l.converted_at IS NULL
        ORDER BY l.created_at DESC NULLS LAST, l.id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


def activate_pending_yes_lead_after_youtube_oauth(
    *,
    user_id: str,
    brand_id: str,
    current_user_context: Optional[dict] = None,
) -> dict[str, object]:
    """Activate a pending lead after a successful YouTube grant."""
    conn = get_db_readonly()
    try:
        lead_row = _pending_yes_lead_for_youtube_activation(
            conn,
            user_id=str(user_id),
            brand_id=str(brand_id),
        )
    finally:
        conn.close()
    if not lead_row:
        return {"activated": False, "reason": "not_pending_yes_lead"}
    result = apply_service_mode(
        str(user_id),
        "autopilot",
        onboarding_autopilot_lead_id=str(lead_row[0]),
        activation_source="youtube_oauth",
        youtube_already_connected=True,
        only_if_not_active=True,
        current_user_context=current_user_context,
    )
    return {
        "activated": bool(result.get("activation_applied")),
        "already_active": not bool(result.get("activation_applied")),
        "lead_id": str(lead_row[0]),
    }


def _build_service_mode_context() -> dict[str, object]:
    user = _current_user()
    if not user:
        return {"show_modal": False}
    if bool(user.get("is_guest")) or int(user.get("guest_video_count") or 0) > 0:
        return {"show_modal": False}
    service_mode = _normalize_service_intent(user.get("service_mode"))
    if service_mode:
        return {"show_modal": False}
    pending_intent = _normalize_service_intent(user.get("pending_service_intent")) or _normalize_service_intent(
        session.get("vs_pending_service_intent")
    )
    active_brand_id = str(current_brand_id() or "").strip()
    if pending_intent == "autopilot" and active_brand_id:
        conn = get_db_readonly()
        try:
            pending_lead = _pending_yes_lead_for_youtube_activation(
                conn,
                user_id=str(user.get("id") or ""),
                brand_id=active_brand_id,
            )
        finally:
            conn.close()
        if pending_lead and not has_refresh_token(user.get("id"), brand_id=active_brand_id):
            return {
                "show_modal": False,
                "show_connect_banner": True,
                "connect_url": url_for(
                    "video_shorts_bp.youtube_authorize",
                    next="/autopilot-connect/complete",
                ),
            }
    if pending_intent == "autopilot" and request.endpoint == "video_shorts_bp.my_videos_page":
        return {"show_modal": False}
    pending_tier = _normalize_service_tier(user.get("pending_service_tier"))
    if pending_tier is None:
        pending_tier = _normalize_service_tier(session.get("vs_pending_service_tier"))
    selected_tier = pending_tier or 15
    return {
        "show_modal": True,
        "auto_open": True,
        "preselected_mode": pending_intent if pending_intent in SERVICE_MODE_VALUES else "",
        "preselected_tier": selected_tier,
        "show_autopilot_confirmation": pending_intent == "autopilot",
        "variant": "autopilot_welcome" if pending_intent == "autopilot" else "choice",
        "autopilot_plans": get_autopilot_plans(DEFAULT_AUTOPILOT_OFFER),
        "diy_plans": get_diy_plans(),
    }


def _is_sequential_digits(value: str) -> bool:
    if not value.isdigit() or len(value) < 8:
        return False
    ascending = "01234567890"
    descending = "09876543210"
    return value in ascending or value in descending


def _is_repeated_single_char(value: str) -> bool:
    return bool(value) and len(set(value)) == 1


def _normalize_password_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").strip().lower())


def _validate_registration_password(email: str, password: str) -> Optional[str]:
    if len(password or "") < 8:
        return "Password must be at least 8 characters."

    lowered = (password or "").strip().lower()
    compact = _normalize_password_token(password)
    if lowered in COMMON_WEAK_PASSWORDS or compact in COMMON_WEAK_PASSWORDS:
        return "This password is too common. Please choose something harder to guess."
    if _is_repeated_single_char(compact):
        return "This password is too common. Please choose something harder to guess."
    if _is_sequential_digits(compact):
        return "This password is too common. Please choose something harder to guess."

    normalized_email = _normalize_auth_email(email)
    email_local = normalized_email.split("@", 1)[0] if "@" in normalized_email else normalized_email
    normalized_local = _normalize_password_token(email_local)
    if normalized_local:
        if compact == normalized_local:
            return "This password is too easy to guess from your email. Please choose a different one."
        if compact.startswith(normalized_local) and len(compact) - len(normalized_local) <= 3:
            remainder = compact[len(normalized_local):]
            if not remainder or remainder.isdigit():
                return "This password is too easy to guess from your email. Please choose a different one."
    return None


def _lookup_user_by_email(email: str):
    email = _normalize_auth_email(email)
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        row = conn.execute(
            """
            SELECT
                CAST(id AS VARCHAR),
                username,
                name,
                email,
                password_hash,
                COALESCE(email_verified, FALSE),
                email_verification_token_hash,
                email_verification_expires_at,
                email_verification_sent_at,
                password_reset_sent_at,
                google_sub
            FROM shorts_users
            WHERE lower(email) = lower(?)
               OR lower(username) = lower(?)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            [email, email],
        ).fetchone()
        return row
    finally:
        conn.close()


def _default_name_from_email(email: str) -> str:
    normalized_email = _normalize_auth_email(email)
    local_part = normalized_email.split("@", 1)[0] if "@" in normalized_email else normalized_email
    cleaned = local_part.replace(".", " ").replace("_", " ").replace("-", " ").strip()
    return cleaned.title() or "Minti Creator"


def _establish_authenticated_session(*, user_id: str, brand_id: Optional[str]) -> None:
    session["vs_user_id"] = str(user_id)
    if brand_id:
        session["vs_brand_id"] = str(brand_id)
    else:
        session.pop("vs_brand_id", None)
    session.permanent = True


def _render_onboarding_magic_link_status_page(*, status: str, status_code: int = 200):
    normalized_status = (status or "").strip().lower() or "invalid"
    allowed_statuses = {"invalid", "expired", "used"}
    if normalized_status not in allowed_statuses:
        normalized_status = "invalid"
    return (
        render_template("vs_onboarding_magic_link_status.html", link_status=normalized_status),
        status_code,
    )


def _create_or_grant_magic_link_user(
    conn,
    *,
    recipient_email: str,
    recipient_name: str = "",
    existing_user_id: Optional[str] = None,
) -> tuple[str, Optional[str], bool]:
    normalized_email = _normalize_auth_email(recipient_email)
    if not normalized_email:
        raise ValueError("recipient_email is required")
    desired_name = str(recipient_name or "").strip() or _default_name_from_email(normalized_email)
    ensure_storage_user_schema(conn)
    ensure_auth_user_schema(conn)
    ensure_brand_schema(conn)
    resolved_existing_user_id = str(existing_user_id or "").strip()
    if not resolved_existing_user_id:
        existing_user = conn.execute(
            """
            SELECT CAST(id AS VARCHAR)
            FROM shorts_users
            WHERE lower(email) = lower(?)
               OR lower(username) = lower(?)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            [normalized_email, normalized_email],
        ).fetchone()
        resolved_existing_user_id = str(existing_user[0] or "").strip() if existing_user else ""
    created_new_user = not bool(resolved_existing_user_id)
    if resolved_existing_user_id:
        user_id = resolved_existing_user_id
        conn.execute(
            """
            UPDATE shorts_users
            SET name = COALESCE(NULLIF(name, ''), ?),
                email = COALESCE(NULLIF(email, ''), ?),
                username = COALESCE(NULLIF(username, ''), ?),
                plan_id = ?,
                email_verified = TRUE,
                email_verified_at = COALESCE(email_verified_at, now()),
                email_verification_token_hash = NULL,
                email_verification_expires_at = NULL,
                updated_at = now()
            WHERE id = ?
            """,
            [
                desired_name,
                normalized_email,
                normalized_email,
                ONBOARDING_MAGIC_LINK_PLAN_ID,
                user_id,
            ],
        )
    else:
        user_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO shorts_users (
                id,
                username,
                password_hash,
                name,
                email,
                role,
                plan_id,
                email_verified,
                email_verified_at,
                created_at
            )
            VALUES (?, ?, NULL, ?, ?, 'member', ?, TRUE, now(), now())
            """,
            [
                user_id,
                normalized_email,
                desired_name,
                normalized_email,
                ONBOARDING_MAGIC_LINK_PLAN_ID,
            ],
        )
    brand = ensure_brand_for_user(conn, user_id=user_id, user_name=desired_name)
    return user_id, brand["id"] if brand else None, created_new_user


def _magic_link_events_to_record(
    *,
    created_new_user: bool,
    existing_event_names: set[str],
) -> list[str]:
    events: list[str] = []
    if created_new_user and "signup" not in existing_event_names:
        events.append("signup")
    if "magic_link_activated" not in existing_event_names:
        events.append("magic_link_activated")
    return events


def _client_ip() -> str:
    forwarded_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if forwarded_ip:
        return forwarded_ip
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",", 1)[0].strip()
    return (request.remote_addr or "").strip()


def normalize_signup_email(email: str) -> str:
    """Normalize email for signup abuse checks without changing the login email."""
    value = _normalize_auth_email(email)
    if "@" not in value:
        return value
    local, domain = value.rsplit("@", 1)
    local = local.split("+", 1)[0]
    domain = domain.strip().lower()
    if domain in {"gmail.com", "googlemail.com"}:
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def _normalized_signup_allowlist() -> set[str]:
    return {normalize_signup_email(email) for email in SIGNUP_ALIAS_ALLOWLIST if email}


def _signup_alias_allowed(email: str) -> bool:
    normalized = normalize_signup_email(email)
    return bool(normalized and normalized in _normalized_signup_allowlist())


@lru_cache(maxsize=1)
def _disposable_email_domains() -> set[str]:
    domains_path = Path(__file__).resolve().parents[1] / "resources" / "disposable_email_domains.txt"
    try:
        return {
            line.strip().lower()
            for line in domains_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
    except FileNotFoundError:
        logger.warning("Disposable email domain list missing: %s", domains_path)
        return set()


def _is_disposable_signup_email(email: str) -> bool:
    value = _normalize_auth_email(email)
    if "@" not in value:
        return False
    domain = value.rsplit("@", 1)[1].lower()
    return domain in _disposable_email_domains()


def _registration_ip_hash(ip: str | None = None) -> str:
    source_ip = (ip if ip is not None else _client_ip()).strip()
    secret = (
        current_app.config.get("SECRET_KEY")
        or os.getenv("SECRET_KEY")
        or os.getenv("FLASK_SECRET_KEY")
        or "minti-signup"
    )
    return hashlib.sha256(f"{secret}:signup:{source_ip}".encode("utf-8")).hexdigest()


def _signup_normalized_email_exists(conn, *, email_normalized: str, exclude_user_id: str = "") -> bool:
    if not email_normalized:
        return False
    row = conn.execute(
        """
        SELECT 1
        FROM shorts_users
        WHERE email_normalized = ?
          AND (? = '' OR CAST(id AS VARCHAR) <> ?)
        LIMIT 1
        """,
        [email_normalized, str(exclude_user_id or ""), str(exclude_user_id or "")],
    ).fetchone()
    return bool(row)


def _signup_ip_limit_exceeded(conn, *, registration_ip_hash: str) -> bool:
    if not registration_ip_hash:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    row = conn.execute(
        """
        SELECT COUNT(*)
        FROM shorts_users
        WHERE registration_ip_hash = ?
          AND COALESCE(is_guest, FALSE) = FALSE
          AND created_at >= ?
        """,
        [registration_ip_hash, cutoff],
    ).fetchone()
    return int(row[0] or 0) >= REGISTER_SUCCESS_LIMIT_PER_IP if row else False


def registration_abuse_error(conn, *, email: str, registration_ip_hash: str, exclude_user_id: str = "") -> str:
    if _is_disposable_signup_email(email):
        return "Please use a permanent email address."
    if _signup_alias_allowed(email):
        return ""
    email_normalized = normalize_signup_email(email)
    if _signup_normalized_email_exists(conn, email_normalized=email_normalized, exclude_user_id=exclude_user_id):
        return "An account with this email already exists — sign in instead."
    if _signup_ip_limit_exceeded(conn, registration_ip_hash=registration_ip_hash):
        return "Too many successful registrations from this network. Please try again later."
    return ""


def _turnstile_token() -> str:
    return (request.form.get("cf-turnstile-response") or "").strip()


def _verify_turnstile_or_fail() -> bool:
    if not turnstile_enabled():
        logger.error("Turnstile verification skipped: TURNSTILE_SITE_KEY is not set")
        return False
    return verify_turnstile_token(token=_turnstile_token(), remote_ip=_client_ip())


def _rate_limit_key(*parts: str) -> list[str]:
    items = [_client_ip()]
    for part in parts:
        normalized = (part or "").strip().lower()
        if normalized:
            items.append(normalized)
    return items


def _resend_verification_for_user(user_row, *, force: bool = False) -> tuple[bool, str, int]:
    user_id = user_row[0]
    email = _normalize_auth_email(user_row[3] or user_row[1] or "")
    display_name = (user_row[2] or user_row[1] or "").strip()
    sent_at = user_row[8]
    if sent_at and getattr(sent_at, "tzinfo", None) is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    if not force:
        allowed, retry_after = can_resend_verification(sent_at)
        if not allowed:
            return False, f"Please wait {retry_after} seconds before requesting another email.", retry_after
    verify_token = generate_email_verification_token()
    token_hash = hash_email_verification_token(verify_token)
    expires_at = verification_token_expiry()
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        conn.execute(
            """
            UPDATE shorts_users
            SET email_verification_token_hash = ?,
                email_verification_expires_at = ?,
                email_verification_sent_at = now(),
                updated_at = now()
            WHERE id = ?
            """,
            [token_hash, expires_at, user_id],
        )
        conn.commit()
    finally:
        conn.close()
    send_verification_email(to_email=email, verify_token=verify_token, recipient_name=display_name)
    return True, "Verification email sent.", 0


def _issue_password_reset_for_user(user_row) -> tuple[bool, int]:
    user_id = user_row[0]
    email = _normalize_auth_email(user_row[3] or user_row[1] or "")
    display_name = (user_row[2] or user_row[1] or "").strip()
    sent_at = user_row[9] if len(user_row) > 9 else None
    if sent_at and getattr(sent_at, "tzinfo", None) is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    allowed, retry_after = can_send_password_reset(sent_at)
    if not allowed:
        return False, retry_after

    reset_token = generate_email_verification_token()
    token_hash = hash_email_verification_token(reset_token)
    expires_at = password_reset_token_expiry()
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        conn.execute(
            """
            UPDATE shorts_users
            SET password_reset_token_hash = ?,
                password_reset_expires_at = ?,
                password_reset_sent_at = now(),
                updated_at = now()
            WHERE id = ?
            """,
            [token_hash, expires_at, user_id],
        )
        conn.commit()
    finally:
        conn.close()
    send_password_reset_email(
        to_email=email,
        reset_token=reset_token,
        recipient_name=display_name,
        setup_password=not bool(user_row[4]),
    )
    return True, 0


def _create_password_reset_token_for_user(conn, *, user_id: str) -> tuple[str, datetime]:
    reset_token = generate_email_verification_token()
    token_hash = hash_email_verification_token(reset_token)
    expires_at = password_reset_token_expiry()
    ensure_storage_user_schema(conn)
    ensure_auth_user_schema(conn)
    conn.execute(
        """
        UPDATE shorts_users
        SET password_reset_token_hash = ?,
            password_reset_expires_at = ?,
            password_reset_sent_at = now(),
            updated_at = now()
        WHERE CAST(id AS VARCHAR) = ?
        """,
        [token_hash, expires_at, str(user_id)],
    )
    return reset_token, expires_at


def _render_login_page(
    *,
    resend_email: str = "",
    prefill_email: str = "",
    resend_retry_after: int = 0,
    status_code: int = 200,
):
    route_kwargs = _build_auth_route_kwargs(include_next=True)
    return (
        render_template(
            "vs_login.html",
            resend_email=resend_email,
            resend_retry_after=max(0, int(resend_retry_after or 0)),
            prefill_email=prefill_email,
            auth_intent=route_kwargs.get("intent", ""),
            auth_tier=route_kwargs.get("tier"),
            auth_plan=route_kwargs.get("plan", ""),
            auth_offer=route_kwargs.get("offer", ""),
            auth_next=route_kwargs.get("next", ""),
            auth_action=route_kwargs.get("action", ""),
            auth_clip=route_kwargs.get("clip", ""),
            register_url=url_for("video_shorts_bp.register", **route_kwargs),
            google_login_url=url_for("video_shorts_bp.google_login", **route_kwargs),
            seo_robots_content="noindex, follow",
        ),
        status_code,
    )


def _render_register_page(*, pending_email: str = "", status_code: int = 200):
    route_kwargs = _build_auth_route_kwargs(include_next=True)
    return (
        render_template(
            "vs_register.html",
            pending_email=pending_email,
            signups_enabled=_signups_enabled(),
            signup_disabled_message=_signup_disabled_message(),
            auth_intent=route_kwargs.get("intent", ""),
            auth_tier=route_kwargs.get("tier"),
            auth_plan=route_kwargs.get("plan", ""),
            auth_offer=route_kwargs.get("offer", ""),
            auth_next=route_kwargs.get("next", ""),
            auth_action=route_kwargs.get("action", ""),
            auth_clip=route_kwargs.get("clip", ""),
            login_url=url_for("video_shorts_bp.login", **route_kwargs),
            google_login_url=url_for("video_shorts_bp.google_login", **route_kwargs),
            seo_robots_content="noindex, follow",
        ),
        status_code,
    )


def _signups_enabled() -> bool:
    return _env_bool("SIGNUPS_ENABLED", SIGNUPS_ENABLED, warn_invalid=True, logger=current_app.logger)


def _signup_disabled_message() -> str:
    return "We're at capacity right now — leave your email and we'll let you know when a spot opens."


def _log_signup_refusal(*, method: str, email: str = "", source: str = "") -> None:
    current_app.logger.warning(
        "Signup refused because signups are disabled method=%s source=%s email=%s",
        method,
        source or "unknown",
        (email or "").strip().lower(),
    )


def _render_forgot_password_page(*, prefill_email: str = "", sent: bool = False, status_code: int = 200):
    return (
        render_template("vs_forgot_password.html", prefill_email=prefill_email, sent=sent),
        status_code,
    )


def _render_check_email_page(
    *,
    email: str,
    verification_invalid: bool = False,
    verification_expired: bool = False,
    delivery_failed: bool = False,
    resend_context: str = "check_email",
    resend_retry_after: int = 0,
    status_code: int = 200,
):
    return (
        render_template(
            "vs_check_email.html",
            email=email,
            masked_email=_mask_email_address(email),
            verification_invalid=verification_invalid,
            verification_expired=verification_expired,
            delivery_failed=delivery_failed,
            resend_email=email,
            resend_context=resend_context,
            resend_retry_after=max(0, int(resend_retry_after or 0)),
        ),
        status_code,
    )


def _current_brand():
    if hasattr(g, "vs_current_brand"):
        return g.vs_current_brand
    user = _current_user()
    if not user:
        g.vs_current_brand = None
        g.vs_brands = []
        return None
    brand, brands = load_brand_context(
        user_id=user.get("id"),
        user_name=user.get("name") or user.get("username"),
        requested_brand_id=session.get("vs_brand_id"),
    )
    g.vs_current_brand = brand
    g.vs_brands = brands
    if brand:
        session["vs_brand_id"] = brand["id"]
    else:
        session.pop("vs_brand_id", None)
    return brand


def _is_authenticated():
    return _current_user() is not None


def _is_guest_user(user: Optional[dict] = None) -> bool:
    candidate = user if user is not None else _current_user()
    return bool(candidate and candidate.get("is_guest"))


def require_admin(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        current_user = getattr(g, "vs_current_user", None) or _current_user()
        if not current_user or (current_user.get("role") or "").strip().lower() != "admin":
            abort(404)
        return view_func(*args, **kwargs)

    return wrapped


def _count_unseen_signup_events_for_admin(admin_user_id: str) -> int:
    user_id = str(admin_user_id or "").strip()
    if not user_id:
        return 0
    conn = None
    try:
        conn = get_db_readonly()
        last_seen_row = conn.execute(
            """
            SELECT admin_users_last_seen_at
            FROM shorts_users
            WHERE CAST(id AS VARCHAR) = ?
            LIMIT 1
            """,
            [user_id],
        ).fetchone()
        last_seen_at = last_seen_row[0] if last_seen_row else None
        # Less noisy on first visit: don't surface the full historical signup backlog.
        if last_seen_at is None:
            return 0
        row = conn.execute(
            """
            SELECT COUNT(*)
            FROM user_events
            WHERE event_name = 'signup'
              AND created_at > ?
            """,
            [last_seen_at],
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _mark_admin_users_seen(admin_user_id: str) -> None:
    user_id = str(admin_user_id or "").strip()
    if not user_id:
        return
    conn = None
    try:
        conn = get_db()
        conn.execute(
            """
            UPDATE shorts_users
            SET admin_users_last_seen_at = now()
            WHERE CAST(id AS VARCHAR) = ?
            """,
            [user_id],
        )
        conn.commit()
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _build_admin_nav_context() -> dict:
    current_user = getattr(g, "vs_current_user", None) or _current_user()
    if not current_user or (current_user.get("role") or "").strip().lower() != "admin":
        return {
            "vs_admin_new_users_badge_count": 0,
        }
    current_user_id = str(current_user.get("id") or "").strip()
    if request.endpoint == "video_shorts_bp.admin_users":
        _mark_admin_users_seen(current_user_id)
    return {
        "vs_admin_new_users_badge_count": _count_unseen_signup_events_for_admin(current_user_id),
    }


def _ensure_onboarding_flag_column(conn) -> None:
    cols = table_columns(conn, "shorts_users")
    if "onboarding_dismissed" in cols:
        return
    try:
        conn.execute(
            "ALTER TABLE shorts_users ADD COLUMN onboarding_dismissed BOOLEAN DEFAULT FALSE"
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _build_onboarding_context() -> dict:
    user = _current_user()
    if not user:
        return {"show_modal": False}

    brand_id = current_brand_id()
    youtube_connected = False
    instagram_connected = False
    source_count = 0
    first_source_channel_id = None
    first_video_channel_id = None
    first_downloadable_video_pk = None
    exports_used = 0
    published_short_count = 0

    try:
        youtube_connected = has_refresh_token(user.get("id"), brand_id=brand_id)
    except Exception:
        youtube_connected = False
    try:
        instagram_connected = bool(get_instagram_credentials(user.get("id")))
    except Exception:
        instagram_connected = False
    try:
        usage_snapshot = get_usage_snapshot_readonly(user["id"])
        exports_used = int(usage_snapshot.get("exports", {}).get("used") or 0)
    except Exception:
        exports_used = 0

    conn = None
    try:
        conn = get_db_readonly()
        if brand_id:
            source_rows = conn.execute(
                """
                SELECT channel_id, channel_url
                FROM youtube_channels
                WHERE owner_user_id = ?
                  AND brand_id = ?
                ORDER BY added_at ASC, channel_id ASC
                """,
                [user["id"], brand_id],
            ).fetchall()
        else:
            source_rows = conn.execute(
                """
                SELECT channel_id, channel_url
                FROM youtube_channels
                WHERE owner_user_id = ?
                  AND brand_id IS NULL
                ORDER BY added_at ASC, channel_id ASC
                """,
                [user["id"]],
            ).fetchall()
        real_sources = [
            row for row in source_rows
            if not str(row[1] or "").startswith("local://")
        ]
        source_count = len(real_sources)
        if real_sources:
            first_source_channel_id = real_sources[0][0]

        if brand_id:
            video_rows = conn.execute(
                """
                SELECT v.id, v.channel_id, COALESCE(lower(v.download_status), '')
                FROM youtube_videos v
                LEFT JOIN youtube_channels c ON c.channel_id = v.channel_id
                WHERE v.owner_user_id = ?
                  AND c.brand_id = ?
                ORDER BY v.published_at DESC NULLS LAST, v.id DESC
                """,
                [user["id"], brand_id],
            ).fetchall()
        else:
            video_rows = conn.execute(
                """
                SELECT v.id, v.channel_id, COALESCE(lower(v.download_status), '')
                FROM youtube_videos v
                LEFT JOIN youtube_channels c ON c.channel_id = v.channel_id
                WHERE v.owner_user_id = ?
                  AND c.brand_id IS NULL
                ORDER BY v.published_at DESC NULLS LAST, v.id DESC
                """,
                [user["id"]],
            ).fetchall()
        if video_rows:
            first_video_channel_id = video_rows[0][1]
        for row in video_rows:
            if row[2] in {"downloaded", "downloaded_deleted"}:
                first_downloadable_video_pk = row[0]
                break

        if brand_id:
            published_short_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM shorts_generated_videos
                    WHERE publish_status = 'published'
                      AND brand_id = ?
                    """,
                    [brand_id],
                ).fetchone()[0]
                or 0
            )
        else:
            published_short_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM shorts_generated_videos
                    WHERE publish_status = 'published'
                      AND brand_id IS NULL
                    """
                ).fetchone()[0]
                or 0
            )
    except Exception:
        source_count = 0
    finally:
        if conn is not None:
            conn.close()

    core_steps = [
        {
            "key": "short",
            "label": "Create your first short",
            "done": published_short_count >= 1,
            "cta_label": "Start",
            "href": url_for("video_shorts_bp.quick_short"),
        },
    ]
    optional_steps = []
    completed_core_steps = sum(1 for step in core_steps if step["done"])
    core_total_steps = len(core_steps)
    core_completed = completed_core_steps >= core_total_steps
    dismissed = bool(user.get("onboarding_dismissed"))

    progress_percent = int((completed_core_steps / core_total_steps) * 100) if core_total_steps else 0

    return {
        "show_modal": False,
        "auto_open": False,
        "core_completed": core_completed,
        "dismissed": dismissed,
        "completed_core_steps": completed_core_steps,
        "core_total_steps": core_total_steps,
        "progress_percent": progress_percent,
        "steps": core_steps + optional_steps,
        "source_count": source_count,
        "exports_used": exports_used,
        "youtube_connected": youtube_connected,
        "instagram_connected": instagram_connected,
        "first_source_channel_id": first_source_channel_id,
        "first_video_channel_id": first_video_channel_id,
        "first_downloadable_video_pk": first_downloadable_video_pk,
    }


def _allowed_netlocs():
    allowed = set()
    base_url = current_app.config.get("BASE_URL") or ""
    base_netloc = urlparse(base_url).netloc
    if base_netloc:
        allowed.add(base_netloc.lower())
    host = request.host or ""
    if host:
        allowed.add(host.lower())
        if ":" in host:
            allowed.add(host.split(":", 1)[0].lower())
    return allowed


def _normalize_next_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    parsed = urlparse(value)
    if parsed.scheme and parsed.netloc:
        if parsed.netloc.lower() not in _allowed_netlocs():
            return None
        path = parsed.path or "/"
        query = f"?{parsed.query}" if parsed.query else ""
        fragment = f"#{parsed.fragment}" if parsed.fragment else ""
        return f"{path}{query}{fragment}"
    if value.startswith("/") and not value.startswith("//"):
        return value
    return None


GUEST_RESUME_ACTIONS = {
    "download",
    "schedule",
    "schedule_all",
    "ai_suggest",
    "create_clip",
    "regenerate",
    "update_clips",
    "new_video",
    "music_upload",
}


def _email_local_name(email: str) -> str:
    local = str(email or "").split("@", 1)[0].split("+", 1)[0]
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", local).strip()
    return cleaned.title() if cleaned else "Creator"


def _normalize_guest_resume_action(value: Optional[str]) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in GUEST_RESUME_ACTIONS else ""


def _normalize_guest_resume_clip(value: Optional[str]) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    return normalized if re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", normalized) else ""


def _guest_resume_values(source=None) -> dict[str, str]:
    values = source or request.values
    return {
        "next": _normalize_next_url(values.get("next")),
        "action": _normalize_guest_resume_action(values.get("action")),
        "clip": _normalize_guest_resume_clip(values.get("clip")),
    }


def _guest_resume_route_kwargs(source=None, *, include_next: bool = True) -> dict[str, str]:
    resume = _guest_resume_values(source or request.args)
    route_kwargs: dict[str, str] = {}
    if include_next and resume["next"]:
        route_kwargs["next"] = resume["next"]
    if resume["action"]:
        route_kwargs["action"] = resume["action"]
    if resume["clip"]:
        route_kwargs["clip"] = resume["clip"]
    return route_kwargs


def _append_resume_params(path: str, *, action: str = "", clip: str = "") -> str:
    clean = _normalize_next_url(path) or url_for("video_shorts_bp.my_videos_page")
    params = {}
    normalized_action = _normalize_guest_resume_action(action)
    normalized_clip = _normalize_guest_resume_clip(clip)
    if normalized_action:
        params["action"] = normalized_action
    if normalized_clip:
        params["clip"] = normalized_clip
    if not params:
        return clean
    separator = "&" if "?" in clean else "?"
    return f"{clean}{separator}{urlencode(params)}"


def _current_guest_session_ids() -> tuple[str, str]:
    current_user = getattr(g, "vs_current_user", None) or _current_user()
    if not _is_guest_user(current_user):
        return "", ""
    return str(current_user.get("id") or ""), str(session.get("vs_brand_id") or "")


def _json_value_for_conn(conn, value) -> str:
    raw = json.dumps(value or {}, ensure_ascii=False, sort_keys=True)
    return raw


def _is_guest_default_brand_name(name: str) -> bool:
    normalized = str(name or "").strip().lower().replace("’", "'")
    return normalized in {"guest brand", "guest's brand", "default brand"}


def _guest_claim_brand_name(conn, *, user_id: str, fallback_email: str = "") -> str:
    row = conn.execute(
        """
        SELECT c.channel_name
        FROM youtube_videos v
        JOIN youtube_channels c ON c.channel_id = v.channel_id
        WHERE CAST(v.owner_user_id AS VARCHAR) = ?
          AND COALESCE(NULLIF(c.channel_name, ''), '') <> ''
        ORDER BY v.id DESC
        LIMIT 1
        """,
        [str(user_id or "").strip()],
    ).fetchone()
    if row and str(row[0] or "").strip():
        return str(row[0]).strip()
    return _email_local_name(fallback_email)


def _rename_guest_default_brand_after_claim(
    conn,
    *,
    user_id: str,
    brand_id: str,
    fallback_email: str = "",
) -> Optional[str]:
    clean_brand_id = str(brand_id or "").strip()
    if not clean_brand_id:
        return None
    row = conn.execute(
        """
        SELECT name
        FROM shorts_brands
        WHERE CAST(id AS VARCHAR) = ?
          AND CAST(owner_user_id AS VARCHAR) = ?
        LIMIT 1
        """,
        [clean_brand_id, str(user_id or "").strip()],
    ).fetchone()
    if not row or not _is_guest_default_brand_name(str(row[0] or "")):
        return None
    desired_name = _guest_claim_brand_name(conn, user_id=user_id, fallback_email=fallback_email)
    conn.execute(
        """
        UPDATE shorts_brands
        SET name = ?,
            slug = ?,
            updated_at = now()
        WHERE CAST(id AS VARCHAR) = ?
        """,
        [desired_name, _slugify_brand_name(desired_name), clean_brand_id],
    )
    return desired_name


def _reset_guest_export_usage_on_claim(conn, *, user_id: str) -> None:
    ensure_usage_metering_schema(conn)
    conn.execute(
        f"""
        UPDATE {USAGE_TABLE}
        SET exports_used = 0,
            updated_at = CURRENT_TIMESTAMP
        WHERE CAST(user_id AS VARCHAR) = ?
        """,
        [str(user_id or "").strip()],
    )


def _update_table_owner_if_present(
    conn,
    table_name: str,
    *,
    guest_user_id: str,
    target_user_id: str,
    guest_brand_id: str = "",
    target_brand_id: str = "",
) -> int:
    cols = table_columns(conn, table_name)
    if not cols:
        return 0
    set_parts = []
    params: list[object] = []
    user_col = ""
    for candidate in ("owner_user_id", "user_id"):
        if candidate in cols:
            user_col = candidate
            set_parts.append(f"{candidate} = ?")
            params.append(target_user_id)
            break
    if "brand_id" in cols and target_brand_id:
        set_parts.append("brand_id = ?")
        params.append(target_brand_id)
    if not user_col or not set_parts:
        return 0
    where = [f"CAST({user_col} AS VARCHAR) = ?"]
    params.append(guest_user_id)
    if "brand_id" in cols and guest_brand_id:
        where.append("(brand_id IS NULL OR CAST(brand_id AS VARCHAR) = ?)")
        params.append(guest_brand_id)
    conn.execute(
        f"UPDATE {table_name} SET {', '.join(set_parts)} WHERE {' AND '.join(where)}",
        params,
    )
    return 1


def _rewrite_guest_render_job_payloads(
    conn,
    *,
    guest_user_id: str,
    target_user_id: str,
    guest_brand_id: str = "",
    target_brand_id: str = "",
) -> int:
    if not table_columns(conn, "shorts_render_jobs"):
        return 0
    rows = conn.execute(
        """
        SELECT id, payload_json
        FROM shorts_render_jobs
        WHERE CAST(user_id AS VARCHAR) = ?
        """,
        [guest_user_id],
    ).fetchall()
    changed = 0
    for job_id, raw_payload in rows:
        payload = raw_payload if isinstance(raw_payload, dict) else None
        if payload is None:
            try:
                payload = json.loads(raw_payload or "{}")
            except Exception:
                payload = {}
        if not isinstance(payload, dict):
            payload = {}
        for key in ("owner_user_id", "user_id", "editor_owner_user_id"):
            if str(payload.get(key) or "") == guest_user_id:
                payload[key] = target_user_id
        if guest_brand_id and target_brand_id:
            for key in ("brand_id", "editor_brand_id"):
                if str(payload.get(key) or "") == guest_brand_id:
                    payload[key] = target_brand_id
        conn.execute(
            """
            UPDATE shorts_render_jobs
            SET user_id = ?,
                payload_json = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [target_user_id, _json_value_for_conn(conn, payload), job_id],
        )
        changed += 1
    return changed


def claim_guest_into(
    conn,
    *,
    target_user_id: str,
    guest_user_id: str,
    target_brand_id: Optional[str] = None,
) -> dict[str, object]:
    guest_user_id = str(guest_user_id or "").strip()
    target_user_id = str(target_user_id or "").strip()
    if not guest_user_id or not target_user_id or guest_user_id == target_user_id:
        return {"claimed": False, "mode": "noop"}
    ensure_storage_user_schema(conn)
    ensure_auth_user_schema(conn)
    ensure_brand_schema(conn)
    guest_row = conn.execute(
        """
        SELECT CAST(id AS VARCHAR), COALESCE(is_guest, FALSE), COALESCE(guest_video_count, 0)
        FROM shorts_users
        WHERE CAST(id AS VARCHAR) = ?
        LIMIT 1
        """,
        [guest_user_id],
    ).fetchone()
    if not guest_row or not bool(guest_row[1]):
        return {"claimed": False, "mode": "already_claimed"}
    guest_object_keys = guest_storage_keys_for_user(conn, guest_user_id)
    target_row = conn.execute(
        "SELECT CAST(id AS VARCHAR), COALESCE(name, username, email, ''), COALESCE(email, username, '') FROM shorts_users WHERE CAST(id AS VARCHAR) = ? LIMIT 1",
        [target_user_id],
    ).fetchone()
    if not target_row:
        return {"claimed": False, "mode": "missing_target"}
    guest_brand = conn.execute(
        """
        SELECT CAST(id AS VARCHAR)
        FROM shorts_brands
        WHERE CAST(owner_user_id AS VARCHAR) = ?
        ORDER BY created_at ASC
        LIMIT 1
        """,
        [guest_user_id],
    ).fetchone()
    guest_brand_id = str(guest_brand[0] or "").strip() if guest_brand else ""
    target_brand = None
    if target_brand_id:
        target_brand = {"id": str(target_brand_id)}
    else:
        target_brand = ensure_brand_for_user(conn, user_id=target_user_id, user_name=str(target_row[1] or "Minti Creator"))
    resolved_target_brand_id = str((target_brand or {}).get("id") or target_brand_id or "").strip()
    moved_tables = []
    for table_name in (
        "youtube_videos",
        "youtube_channels",
        "shorts_generated_videos",
        "shorts_storage_assets",
        "shorts_static_images",
        "shorts_background_preferences",
        "shorts_static_image_categories",
        "shorts_categories",
        "image_to_video_jobs",
        "shorts_quick_sessions",
        "shorts_instagram_queue",
        "shorts_facebook_queue",
        "shorts_tiktok_queue",
        "user_events",
    ):
        if _update_table_owner_if_present(
            conn,
            table_name,
            guest_user_id=guest_user_id,
            target_user_id=target_user_id,
            guest_brand_id=guest_brand_id,
            target_brand_id=resolved_target_brand_id,
        ):
            moved_tables.append(table_name)
    rewritten_jobs = _rewrite_guest_render_job_payloads(
        conn,
        guest_user_id=guest_user_id,
        target_user_id=target_user_id,
        guest_brand_id=guest_brand_id,
        target_brand_id=resolved_target_brand_id,
    )
    if resolved_target_brand_id:
        _rename_guest_default_brand_after_claim(
            conn,
            user_id=target_user_id,
            brand_id=resolved_target_brand_id,
            fallback_email=str(target_row[2] or ""),
        )
    tag_result = remove_guest_tag_from_keys(guest_object_keys)
    try:
        conn.execute(
            """
            UPDATE shorts_users
            SET service_mode = COALESCE(NULLIF(service_mode, ''), 'self'),
                service_mode_chosen_at = COALESCE(service_mode_chosen_at, now()),
                onboarding_dismissed = TRUE,
                guest_video_count = GREATEST(COALESCE(guest_video_count, 0), ?),
                updated_at = now()
            WHERE CAST(id AS VARCHAR) = ?
            """,
            [max(1, int(guest_row[2] or 0)), target_user_id],
        )
    except Exception:
        logger.warning("Guest claim service-mode default skipped target_user_id=%s", target_user_id, exc_info=True)
    if guest_brand_id:
        try:
            conn.execute("DELETE FROM shorts_brands WHERE CAST(id AS VARCHAR) = ?", [guest_brand_id])
        except Exception:
            logger.warning("Guest brand delete skipped during claim guest_brand_id=%s", guest_brand_id, exc_info=True)
    conn.execute("DELETE FROM shorts_users WHERE CAST(id AS VARCHAR) = ?", [guest_user_id])
    return {
        "claimed": True,
        "mode": "move",
        "target_brand_id": resolved_target_brand_id,
        "moved_tables": moved_tables,
        "rewritten_jobs": rewritten_jobs,
        "guest_tag_cleanup": tag_result,
    }


@video_shorts_bp.before_request
def _guard_video_shorts():
    # No generated media or private JSON may bypass the ownership routes.
    if request.endpoint == "video_shorts_bp.static":
        from pathlib import PurePosixPath
        filename = str((request.view_args or {}).get("filename") or "").replace("\\", "/")
        parts = PurePosixPath(filename).parts
        if ".." in parts or (parts and parts[0] == "shorts"):
            abort(404)
    # allow static and login and API endpoints
    allowed = {
        "video_shorts_bp.login",
        "video_shorts_bp.register",
        "video_shorts_bp.register_check_email",
        "video_shorts_bp.verify_email",
        "video_shorts_bp.resend_verification_email",
        "video_shorts_bp.forgot_password",
        "video_shorts_bp.reset_password",
        "video_shorts_bp.google_login",
        "video_shorts_bp.google_oauth_callback",
        "video_shorts_bp.logout",
        "video_shorts_bp.privacy_page",
        "video_shorts_bp.data_deletion_page",
        "video_shorts_bp.terms_page",
        "video_shorts_bp.contact_page",
        "video_shorts_bp.free_tool_youtube_to_shorts",
        "video_shorts_bp.free_tool_youtube_to_shorts_tr",
        "video_shorts_bp.free_tool_event",
        "video_shorts_bp.quick_short_youtube_metadata",
        "video_shorts_bp.static",
        "video_shorts_bp.caption_tasks",
        "video_shorts_bp.caption_result",
        "video_shorts_bp.caption_status",
        "video_shorts_bp.download_status",
        "video_shorts_bp.download_tasks",
        "video_shorts_bp.client_error_api",
        "video_shorts_bp.public_short_watch_page",
        "video_shorts_bp.public_short_watch_event",
        "video_shorts_bp.redeem_onboarding_magic_link",
        "video_shorts_bp.redeem_youtube_connect_token",
        "video_shorts_bp.customer_notification_click",
        "video_shorts_bp.monthly_report_click",
        "video_shorts_bp.stats_report_render",
        "video_shorts_bp.serve_media",
        "video_shorts_bp.serve_instagram_media_proxy",
        "video_shorts_bp.serve_short_media",
        "video_shorts_bp.serve_short_preview",
        "video_shorts_bp.home",
        "video_shorts_bp.blog_index",
        "video_shorts_bp.blog_article",
        "video_shorts_bp.legacy_ai_clipping_comparison_redirect",
        "video_shorts_bp.legacy_doctors_shorts_guide_redirect",
        "video_shorts_bp.switch_brand",
        "video_shorts_bp.set_default_brand",
        "video_shorts_bp.create_brand",
        "video_shorts_bp.create_checkout_session_route",
        "video_shorts_bp.billing_webhook",
        # This read-only route enforces admin role itself so unauthorized access
        # returns an explicit 403 instead of the general admin-path 404.
        "video_shorts_bp.admin_pricing",
    }
    if request.endpoint in allowed:
        return
    if request.endpoint and request.endpoint.startswith("video_shorts_bp."):
        current_user = getattr(g, "vs_current_user", None) or _current_user()
        if not current_user:
            if (request.path or "").startswith("/video_shorts/admin/"):
                abort(404)
            return redirect(url_for("video_shorts_bp.login", next=request.url))
        if _is_guest_user(current_user):
            guest_allowed = {
                "video_shorts_bp.login",
                "video_shorts_bp.register",
                "video_shorts_bp.register_check_email",
                "video_shorts_bp.verify_email",
                "video_shorts_bp.resend_verification_email",
                "video_shorts_bp.forgot_password",
                "video_shorts_bp.reset_password",
                "video_shorts_bp.google_login",
                "video_shorts_bp.google_oauth_callback",
                "video_shorts_bp.logout",
                "video_shorts_bp.free_tool_youtube_to_shorts",
                "video_shorts_bp.free_tool_youtube_to_shorts_tr",
                "video_shorts_bp.free_tool_processing_status",
                "video_shorts_bp.free_tool_event",
                "video_shorts_bp.static",
                "video_shorts_bp.serve_media",
                "video_shorts_bp.generate_short",
                "video_shorts_bp.auto_suggest_render_status",
                "video_shorts_bp.generate_preview_frame_start",
                "video_shorts_bp.generate_preview_frame_status",
                "video_shorts_bp.transcribe_video_status",
                "video_shorts_bp.edit_segment_text",
                "video_shorts_bp.update_segment_non_speech",
                "video_shorts_bp.save_short_settings",
                "video_shorts_bp.save_crop_area",
                "video_shorts_bp.add_clip_section",
                "video_shorts_bp.edit_clip_title_time",
                "video_shorts_bp.autoclip_video",
                "video_shorts_bp.regenerate_clip_video",
                "video_shorts_bp.download_generated_clip",
                "video_shorts_bp.upload_clip_to_youtube",
                "video_shorts_bp.create_clip_plan",
                "video_shorts_bp.create_clip_plan_start",
                "video_shorts_bp.create_clip_plan_v2",
                "video_shorts_bp.create_clip_plan_v3",
                "video_shorts_bp.create_clip_plan_v4",
                "video_shorts_bp.render_job_status_api",
                "video_shorts_bp.usage_api",
                "video_shorts_bp.client_error_api",
            }
            if request.endpoint not in guest_allowed:
                wants_json = (
                    request.is_json
                    or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                    or request.path.startswith("/video_shorts/api/")
                    or request.method != "GET"
                )
                if wants_json:
                    return jsonify(success=False, message="Create a free account to continue."), 403
                return redirect("/tools/youtube-to-shorts")


@video_shorts_bp.before_request
def _track_authenticated_customer_activity() -> None:
    try:
        current_user = getattr(g, "vs_current_user", None)
        if current_user is None:
            current_user = load_activity_user_context(str(session.get("vs_user_id") or ""))
        record_authenticated_activity(current_user)
    except Exception:
        logger.exception("Authenticated activity hook failed; request will continue")


@video_shorts_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        clean_email_redirect = _remember_legacy_email_query_and_redirect("video_shorts_bp.login")
        if clean_email_redirect is not None:
            return clean_email_redirect
        choice = _current_auth_choice(include_request_values=True)
        if choice["intent"] or choice["plan_id"]:
            _stash_auth_choice(
                intent=str(choice["intent"] or ""),
                tier=choice["tier"],
                plan_id=str(choice["plan_id"] or ""),
                offer=str(choice["offer"] or ""),
            )
    if _is_authenticated() and not _is_guest_user():
        nxt = (
            _normalize_next_url(request.args.get("next"))
            or pending_free_tool_landing_path()
            or url_for("video_shorts_bp.my_videos_page")
        )
        return redirect(nxt)
    error = None
    prefill_email = _normalize_auth_email(session.get(AUTH_EMAIL_SESSION_KEY) or "")
    resend_email = ""
    if request.method == "POST":
        resume = _guest_resume_values(request.form)
        guest_user_id, guest_brand_id = _current_guest_session_ids()
        post_choice = {
            "intent": _normalize_service_intent(request.form.get("intent")),
            "tier": _normalize_service_tier(request.form.get("tier")),
            "plan_id": _normalize_self_serve_plan(request.form.get("plan")),
            "offer": normalize_pricing_offer(request.form.get("offer")),
        }
        _stash_auth_choice(
            intent=post_choice["intent"],
            tier=post_choice["tier"],
            plan_id=post_choice["plan_id"],
            offer=post_choice["offer"],
        )
        username = _normalize_auth_email(request.form.get("username") or "")
        password = request.form.get("password") or ""
        prefill_email = username
        allowed, _retry_after = check_rate_limits("auth-login", _rate_limit_key(username), LOGIN_RATE_LIMITS)
        if not allowed:
            flash("Too many attempts. Please try again later.", "danger")
            return _render_login_page(resend_email=resend_email, prefill_email=prefill_email, status_code=429)
        if not _verify_turnstile_or_fail():
            flash("Verification failed. Please try again.", "danger")
            return _render_login_page(resend_email=resend_email, prefill_email=prefill_email, status_code=400)
        if not username or not password:
            error = "Email and password are required."
        else:
            conn = get_db()
            ensure_storage_user_schema(conn)
            ensure_auth_user_schema(conn)
            row = conn.execute(
                """
                SELECT CAST(id AS VARCHAR), username, password_hash, name, COALESCE(email_verified, FALSE),
                       COALESCE(guest_video_count, 0)
                FROM shorts_users
                WHERE (lower(username) = lower(?)
                   OR lower(email) = lower(?))
                  AND COALESCE(is_guest, FALSE) = FALSE
                """,
                [username, username],
            ).fetchone()
            conn.close()
            if not row:
                error = "Account not found."
            elif not row[2]:
                error = "This account uses Google sign-in. Please use the Google option."
            elif not bool(row[4]):
                error = "Please verify your email first."
                resend_email = username
            elif not check_password_hash(row[2], password):
                error = "Incorrect password."
            else:
                brand_conn = get_db()
                try:
                    ensure_storage_user_schema(brand_conn)
                    ensure_auth_user_schema(brand_conn)
                    ensure_brand_schema(brand_conn)
                    brand = ensure_brand_for_user(
                        brand_conn,
                        user_id=row[0],
                        user_name=row[3] or row[1],
                    )
                    if guest_user_id:
                        claim_result = claim_guest_into(
                            brand_conn,
                            target_user_id=row[0],
                            guest_user_id=guest_user_id,
                            target_brand_id=(brand or {}).get("id"),
                        )
                        if claim_result.get("claimed"):
                            track_free_tool_event(
                                "free_tool_claim",
                                current_user={"id": row[0], "email": row[1]},
                                status="existing_account",
                                metadata=_free_tool_claim_metadata(mode=claim_result.get("mode")),
                            )
                        brand_conn.commit()
                        if claim_result.get("target_brand_id"):
                            brand = {"id": claim_result["target_brand_id"]}
                finally:
                    brand_conn.close()
                _establish_authenticated_session(
                    user_id=row[0],
                    brand_id=(brand or {}).get("id"),
                )
                record_successful_login(row[0], "password")
                g.vs_current_user = None
                pending_conn = get_db()
                try:
                    sync_pending_free_tool_video_after_auth(pending_conn, row[0])
                    pending_conn.commit()
                finally:
                    pending_conn.close()
                if post_choice["intent"]:
                    persist_conn = get_db()
                    try:
                        ensure_storage_user_schema(persist_conn)
                        ensure_auth_user_schema(persist_conn)
                        _persist_pending_service_choice(
                            persist_conn,
                            user_id=row[0],
                            intent=str(post_choice["intent"]),
                            tier=post_choice["tier"],
                        )
                        persist_conn.commit()
                    finally:
                        persist_conn.close()
                just_verified_user_id = str(session.pop("vs_just_verified_user_id", "") or "")
                first_account_login = just_verified_user_id == str(row[0] or "")
                claimed_from_guest = bool(guest_user_id) or int(row[5] or 0) > 0
                welcome_prefix = "Welcome" if first_account_login or claimed_from_guest else "Welcome back"
                flash(f"{welcome_prefix}, {_email_local_name(row[1] or row[3] or '')}!", "success")
                nxt = (
                    resume["next"]
                    or _normalize_next_url(request.args.get("next"))
                    or pending_free_tool_landing_path()
                    or url_for("video_shorts_bp.my_videos_page")
                )
                return redirect(_append_resume_params(nxt, action=resume["action"], clip=resume["clip"]))
    if error:
        flash(error, "danger")
    return _render_login_page(resend_email=resend_email, prefill_email=prefill_email)


@video_shorts_bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        choice = _current_auth_choice(include_request_values=True)
        if choice["intent"] or choice["plan_id"]:
            _stash_auth_choice(
                intent=str(choice["intent"] or ""),
                tier=choice["tier"],
                plan_id=str(choice["plan_id"] or ""),
                offer=str(choice["offer"] or ""),
            )
    if _is_authenticated() and not _is_guest_user():
        return redirect(pending_free_tool_landing_path() or url_for("video_shorts_bp.my_videos_page"))
    error = None
    pending_email = ""
    signups_enabled = _signups_enabled()
    if request.method == "POST":
        resume = _guest_resume_values(request.form)
        guest_user_id, guest_brand_id = _current_guest_session_ids()
        post_choice = {
            "intent": _normalize_service_intent(request.form.get("intent")),
            "tier": _normalize_service_tier(request.form.get("tier")),
            "plan_id": _normalize_self_serve_plan(request.form.get("plan")),
            "offer": normalize_pricing_offer(request.form.get("offer")),
        }
        _stash_auth_choice(
            intent=post_choice["intent"],
            tier=post_choice["tier"],
            plan_id=post_choice["plan_id"],
            offer=post_choice["offer"],
        )
        email = _normalize_auth_email(request.form.get("email") or "")
        password = request.form.get("password") or ""
        password_confirm = request.form.get("password_confirm") or ""
        pending_email = email
        if not signups_enabled:
            _log_signup_refusal(method="password", email=email, source="register_post")
            flash(_signup_disabled_message(), "warning")
            return _render_register_page(pending_email=pending_email, status_code=403)
        allowed, _retry_after = check_rate_limits("auth-register", _rate_limit_key(email), REGISTER_RATE_LIMITS)
        if not allowed:
            flash("Too many attempts. Please try again later.", "danger")
            return _render_register_page(pending_email=pending_email, status_code=429)
        if not _verify_turnstile_or_fail():
            flash("Verification failed. Please try again.", "danger")
            return _render_register_page(pending_email=pending_email, status_code=400)
        if not email:
            error = "Email is required."
        elif "@" not in email:
            error = "Please enter a valid email."
        else:
            password_error = _validate_registration_password(email, password)
            if password_error:
                error = password_error
        if not error and password != password_confirm:
            error = "Passwords do not match."
        if not error:
            conn = get_db()
            ensure_storage_user_schema(conn)
            ensure_auth_user_schema(conn)
            email_normalized = normalize_signup_email(email)
            registration_ip_hash = _registration_ip_hash()
            error = registration_abuse_error(
                conn,
                email=email,
                registration_ip_hash=registration_ip_hash,
                exclude_user_id=guest_user_id or "",
            )
            if error:
                conn.close()
            else:
                username = email
                name = _email_local_name(email)
                user_id = guest_user_id or str(uuid4())
                verify_token = generate_email_verification_token()
                verify_token_hash = hash_email_verification_token(verify_token)
                verify_expires_at = verification_token_expiry()
                ensure_brand_schema(conn)
                if guest_user_id:
                    conn.execute(
                        """
                        UPDATE shorts_users
                        SET username = ?,
                            password_hash = ?,
                            name = ?,
                            email = ?,
                            email_normalized = ?,
                            registration_ip_hash = ?,
                            role = 'member',
                            plan_id = ?,
                            email_verified = FALSE,
                            email_verification_token_hash = ?,
                            email_verification_expires_at = ?,
                            email_verification_sent_at = now(),
                            pending_service_intent = ?,
                            pending_service_tier = ?,
                            pricing_offer = CASE
                                WHEN pricing_offer IS NULL
                                 AND COALESCE(service_mode, '') = ''
                                 AND NULLIF(trim(COALESCE(stripe_subscription_id, '')), '') IS NULL
                                THEN ? ELSE pricing_offer END,
                            service_mode = COALESCE(NULLIF(service_mode, ''), 'self'),
                            service_mode_chosen_at = COALESCE(service_mode_chosen_at, now()),
                            onboarding_dismissed = TRUE,
                            is_guest = FALSE,
                            guest_resume_next = ?,
                            guest_resume_action = ?,
                            guest_resume_clip = ?,
                            updated_at = now()
                        WHERE CAST(id AS VARCHAR) = ?
                        """,
                        [
                            username,
                            generate_password_hash(password),
                            name,
                            email,
                            email_normalized,
                            registration_ip_hash,
                            DEFAULT_USER_PLAN_ID,
                            verify_token_hash,
                            verify_expires_at,
                            post_choice["intent"] or None,
                            post_choice["tier"],
                            post_choice["offer"] or None,
                            resume["next"],
                            resume["action"] or None,
                            resume["clip"] or None,
                            user_id,
                        ],
                    )
                    brand = ensure_brand_for_user(conn, user_id=user_id, user_name=name)
                    _rename_guest_default_brand_after_claim(
                        conn,
                        user_id=user_id,
                        brand_id=str((brand or {}).get("id") or ""),
                        fallback_email=email,
                    )
                    _reset_guest_export_usage_on_claim(conn, user_id=user_id)
                    track_free_tool_event(
                        "free_tool_claim",
                        current_user={"id": user_id, "email": email, "username": username},
                        status="new_account",
                        metadata=_free_tool_claim_metadata(mode="in_place"),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO shorts_users (
                            id, username, password_hash, name, email, email_normalized,
                            registration_ip_hash, role, plan_id,
                            email_verified, email_verification_token_hash, email_verification_expires_at,
                            email_verification_sent_at, pending_service_intent, pending_service_tier, pricing_offer,
                            guest_resume_next, guest_resume_action, guest_resume_clip, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'member', ?, FALSE, ?, ?, now(), ?, ?, ?, ?, ?, ?, now())
                        """,
                        [
                            user_id,
                            username,
                            generate_password_hash(password),
                            name,
                            email,
                            email_normalized,
                            registration_ip_hash,
                            DEFAULT_USER_PLAN_ID,
                            verify_token_hash,
                            verify_expires_at,
                            post_choice["intent"] or None,
                            post_choice["tier"],
                            post_choice["offer"] or None,
                            resume["next"],
                            resume["action"] or None,
                            resume["clip"] or None,
                        ],
                    )
                    create_brand_record(
                        conn,
                        user_id=user_id,
                        name=f"{name} Workspace",
                        make_default=True,
                    )
                persist_pending_free_tool_video(conn, user_id)
                conn.commit()
                persisted = conn.execute(
                    """
                    SELECT CAST(id AS VARCHAR), email, COALESCE(email_verified, FALSE), email_verification_token_hash
                    FROM shorts_users
                    WHERE lower(email) = lower(?)
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    [email],
                ).fetchone()
                logger.info(
                    "Register persistence check: email=%s committed=%s token_present=%s user_id=%s",
                    email,
                    bool(persisted),
                    bool(persisted and persisted[3]),
                    persisted[0] if persisted else None,
                )
                conn.close()
                if guest_user_id:
                    session.pop("vs_user_id", None)
                    session.pop("vs_brand_id", None)
                    g.vs_current_user = None
                track_event(user_id, "signup", metadata={"method": "email"})
                queue_client_ga4_event(
                    "sign_up",
                    {"method": "email"},
                    current_user={"id": user_id, "email": email, "username": username, "role": "member"},
                )
                _remember_auth_email(email)
                try:
                    send_verification_email(to_email=email, verify_token=verify_token, recipient_name=name)
                except Exception:
                    logger.exception("Failed to send verification email for user=%s", user_id)
                    flash("Your account was created, but we couldn't send the verification email. Please try again.", "danger")
                    return redirect(url_for("video_shorts_bp.register_check_email", delivery_failed=1))
                return redirect(url_for("video_shorts_bp.register_check_email"))
    if error:
        flash(error, "danger")
    return _render_register_page(pending_email=pending_email)


@video_shorts_bp.route("/register/check-email", methods=["GET"])
def register_check_email():
    clean_email_redirect = _remember_legacy_email_query_and_redirect("video_shorts_bp.register_check_email")
    if clean_email_redirect is not None:
        return clean_email_redirect
    email = _normalize_auth_email(session.get(AUTH_EMAIL_SESSION_KEY) or "")
    if not email:
        return redirect(url_for("video_shorts_bp.register"))
    delivery_failed = str(request.args.get("delivery_failed") or "").strip().lower() in {"1", "true", "yes"}
    return render_template(
        "vs_check_email.html",
        email=email,
        masked_email=_mask_email_address(email),
        verification_invalid=False,
        verification_expired=False,
        delivery_failed=delivery_failed,
        resend_email=email,
        resend_context="check_email",
    )


@video_shorts_bp.route("/verify-email", methods=["GET"])
def verify_email():
    token = (request.args.get("token") or "").strip()
    if not token:
        flash("That verification link is invalid.", "danger")
        return render_template(
            "vs_check_email.html",
            email="",
            masked_email="",
            verification_invalid=True,
            verification_expired=False,
            resend_email="",
            resend_context="verify_invalid",
        )
    token_hash = hash_email_verification_token(token)
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        row = conn.execute(
            """
            SELECT
                CAST(id AS VARCHAR),
                email,
                username,
                COALESCE(email_verified, FALSE),
                email_verification_expires_at,
                guest_resume_next,
                guest_resume_action,
                guest_resume_clip
            FROM shorts_users
            WHERE email_verification_token_hash = ?
            LIMIT 1
            """,
            [token_hash],
        ).fetchone()
        logger.info("Verify email lookup: token_found=%s", bool(row))
        if not row:
            flash("That verification link is invalid.", "danger")
            return render_template(
                "vs_check_email.html",
                email="",
                masked_email="",
                verification_invalid=True,
                verification_expired=False,
                resend_email="",
                resend_context="verify_invalid",
            )
        expires_at = row[4]
        now_utc = datetime.now(timezone.utc)
        if expires_at and getattr(expires_at, "tzinfo", None) is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if bool(row[3]):
            flash("Email already verified. You can sign in.", "success")
            _remember_auth_email(row[1] or row[2] or "")
            login_kwargs = {}
            if _normalize_next_url(row[5] if len(row) > 5 else None):
                login_kwargs["next"] = _normalize_next_url(row[5])
            action = _normalize_guest_resume_action(row[6] if len(row) > 6 else "")
            clip = _normalize_guest_resume_clip(row[7] if len(row) > 7 else "")
            if action:
                login_kwargs["action"] = action
            if clip:
                login_kwargs["clip"] = clip
            return redirect(url_for("video_shorts_bp.login", **login_kwargs))
        if not expires_at or expires_at < now_utc:
            flash("That verification link has expired.", "warning")
            return render_template(
                "vs_check_email.html",
                email=_normalize_auth_email(row[1] or row[2] or ""),
                masked_email=_mask_email_address(_normalize_auth_email(row[1] or row[2] or "")),
                verification_invalid=False,
                verification_expired=True,
                resend_email=_normalize_auth_email(row[1] or row[2] or ""),
                resend_context="verify_expired",
            )
        conn.execute(
            """
            UPDATE shorts_users
            SET email_verified = TRUE,
                email_verified_at = now(),
                email_verification_token_hash = NULL,
                email_verification_expires_at = NULL,
                updated_at = now()
            WHERE id = ?
            """,
            [row[0]],
        )
        conn.commit()
        session["vs_just_verified_user_id"] = str(row[0] or "")
    finally:
        conn.close()
    try:
        send_membership_activated_emails(user_id=row[0], signup_method="Email")
    except Exception:
        logger.exception("Membership activation email orchestration failed after verify_email for user=%s", row[0])
    flash("Email verified. You can sign in.", "success")
    _remember_auth_email(row[1] or row[2] or "")
    login_kwargs = {}
    if _normalize_next_url(row[5] if len(row) > 5 else None):
        login_kwargs["next"] = _normalize_next_url(row[5])
    action = _normalize_guest_resume_action(row[6] if len(row) > 6 else "")
    clip = _normalize_guest_resume_clip(row[7] if len(row) > 7 else "")
    if action:
        login_kwargs["action"] = action
    if clip:
        login_kwargs["clip"] = clip
    return redirect(url_for("video_shorts_bp.login", **login_kwargs))


@video_shorts_bp.route("/verification/resend", methods=["POST"])
def resend_verification_email():
    email = _normalize_auth_email(request.form.get("email") or request.args.get("email") or "")
    context = (request.form.get("context") or request.args.get("context") or "login").strip()
    allowed, retry_after = check_rate_limits("auth-resend-verification", _rate_limit_key(email), RESEND_VERIFICATION_RATE_LIMITS)
    if not allowed:
        flash(f"You can resend in {retry_after} seconds.", "warning")
        if context != "login":
            return _render_check_email_page(
                email=email,
                resend_context=context or "check_email",
                resend_retry_after=retry_after,
                status_code=429,
            )
        return _render_login_page(
            resend_email=email,
            prefill_email=email,
            resend_retry_after=retry_after,
            status_code=429,
        )
    if not email:
        flash("Enter your email address first.", "warning")
        return redirect(url_for("video_shorts_bp.login"))
    user_row = _lookup_user_by_email(email)
    logger.info("Resend verification lookup: email=%s found=%s", email, bool(user_row))
    if not user_row:
        flash("We couldn't find an account with that email.", "warning")
        return redirect(url_for("video_shorts_bp.register"))
    if bool(user_row[5]):
        flash("This email is already verified. You can sign in.", "success")
        _remember_auth_email(email)
        return redirect(url_for("video_shorts_bp.login"))
    try:
        ok, message, _retry_after = _resend_verification_for_user(user_row)
    except Exception:
        logger.exception("Failed to resend verification email for %s", email)
        flash("We couldn't send the verification email right now. Please try again.", "danger")
        _remember_auth_email(email)
        if context != "login":
            return redirect(url_for("video_shorts_bp.register_check_email"))
        return redirect(url_for("video_shorts_bp.login"))
    flash(message, "success" if ok else "warning")
    _remember_auth_email(email)
    if context != "login":
        return redirect(url_for("video_shorts_bp.register_check_email"))
    return redirect(url_for("video_shorts_bp.login"))


@video_shorts_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    prefill_email = _normalize_auth_email(session.get(AUTH_EMAIL_SESSION_KEY) or "")
    if request.method == "GET":
        query_email = _normalize_auth_email(request.args.get("email") or "")
        if query_email:
            prefill_email = _remember_auth_email(query_email)
    sent = False
    if request.method == "POST":
        email = _normalize_auth_email(request.form.get("email") or "")
        prefill_email = email
        _remember_auth_email(email)
        allowed, _retry_after = check_rate_limits("auth-forgot-password", _rate_limit_key(email), FORGOT_PASSWORD_RATE_LIMITS)
        if not allowed:
            flash("Too many attempts. Please try again later.", "danger")
            return _render_forgot_password_page(prefill_email=prefill_email, sent=False, status_code=429)
        if not _verify_turnstile_or_fail():
            flash("Verification failed. Please try again.", "danger")
            return _render_forgot_password_page(prefill_email=prefill_email, sent=False, status_code=400)
        neutral_message = "If an account exists for that email, we've sent a password reset link."
        if email:
            user_row = _lookup_user_by_email(email)
            try:
                # Passwordless magic-link accounts must be able to establish a password here too.
                if user_row and bool(user_row[5]):
                    _issued, _retry_after = _issue_password_reset_for_user(user_row)
            except Exception:
                logger.exception("Failed to issue password reset email for %s", email)
        flash(neutral_message, "success")
        sent = True
    return render_template("vs_forgot_password.html", prefill_email=prefill_email, sent=sent)


@video_shorts_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    token = (request.values.get("token") or "").strip()
    if not token:
        return render_template("vs_reset_password.html", token="", token_invalid=True, token_expired=False)
    if request.method == "POST":
        allowed, _retry_after = check_rate_limits("auth-reset-password", _rate_limit_key(token), RESET_PASSWORD_RATE_LIMITS)
        if not allowed:
            flash("Too many attempts. Please try again later.", "danger")
            return render_template("vs_reset_password.html", token=token, token_invalid=False, token_expired=False), 429
    token_hash = hash_email_verification_token(token)
    conn = get_db()
    row = None
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        row = conn.execute(
            """
            SELECT
                CAST(id AS VARCHAR),
                email,
                username,
                password_reset_expires_at
            FROM shorts_users
            WHERE password_reset_token_hash = ?
            LIMIT 1
            """,
            [token_hash],
        ).fetchone()
        if not row:
            return render_template("vs_reset_password.html", token=token, token_invalid=True, token_expired=False)
        expires_at = row[3]
        now_utc = datetime.now(timezone.utc)
        if expires_at and getattr(expires_at, "tzinfo", None) is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if not expires_at or expires_at < now_utc:
            _remember_auth_email(row[1] or row[2] or "")
            return render_template(
                "vs_reset_password.html",
                token=token,
                token_invalid=False,
                token_expired=True,
                email=_normalize_auth_email(row[1] or row[2] or ""),
            )
        if request.method == "POST":
            password = request.form.get("password") or ""
            password_confirm = request.form.get("password_confirm") or ""
            email = _normalize_auth_email(row[1] or row[2] or "")
            password_error = _validate_registration_password(email, password)
            if password_error:
                flash(password_error, "danger")
                return render_template("vs_reset_password.html", token=token, token_invalid=False, token_expired=False)
            if password != password_confirm:
                flash("Passwords do not match.", "danger")
                return render_template("vs_reset_password.html", token=token, token_invalid=False, token_expired=False)
            conn.execute(
                """
                UPDATE shorts_users
                SET password_hash = ?,
                    password_reset_token_hash = NULL,
                    password_reset_expires_at = NULL,
                    password_reset_sent_at = NULL,
                    updated_at = now()
                WHERE id = ?
                """,
                [generate_password_hash(password), row[0]],
            )
            conn.commit()
            track_event(
                row[0],
                "password_set",
                metadata={"source": "reset", "is_internal": bool(is_internal_request())},
            )
            flash("Your password has been reset. You can sign in.", "success")
            _remember_auth_email(email)
            return redirect(url_for("video_shorts_bp.login"))
    finally:
        conn.close()
    return render_template("vs_reset_password.html", token=token, token_invalid=False, token_expired=False)


@video_shorts_bp.route("/my-videos/welcome/password", methods=["POST"])
def set_welcome_card_password():
    user = _current_user()
    if not user or _is_guest_user(user):
        return jsonify(ok=False, message="Authentication required."), 401
    allowed, _retry_after = check_rate_limits(
        "welcome-card-password", [str(user.get("id") or ""), request.remote_addr or ""],
        [RateLimitRule(limit=8, window_seconds=3600)],
    )
    if not allowed:
        return jsonify(ok=False, message="Too many attempts. Please try again later."), 429
    payload = request.get_json(silent=True) or {}
    password = str(payload.get("password") or "")
    source = str(payload.get("source") or "modal").strip().lower()
    if source not in {"modal", "header_link"}:
        source = "modal"
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        row = conn.execute(
            """
            SELECT COALESCE(email, username, ''), password_hash, google_sub
            FROM shorts_users
            WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
            LIMIT 1
            """,
            [user["id"]],
        ).fetchone()
        if not row:
            return jsonify(ok=False, message="Account not found."), 404
        if str(row[1] or "").strip() or str(row[2] or "").strip():
            return jsonify(ok=True, already_configured=True, message="Your sign-in method is already set.")
        password_error = _validate_registration_password(_normalize_auth_email(row[0]), password)
        if password_error:
            return jsonify(ok=False, message=password_error), 400
        conn.execute(
            "UPDATE shorts_users SET password_hash = ?, updated_at = now() WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)",
            [generate_password_hash(password), user["id"]],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        current_app.logger.exception("Welcome-card password save failed user_id=%s", user.get("id"))
        return jsonify(ok=False, message="Password could not be saved."), 500
    finally:
        conn.close()
    track_event(
        user["id"],
        "password_set",
        metadata={"source": source, "is_internal": bool(is_internal_request())},
    )
    user["has_password"] = True
    g.vs_current_user = user
    return jsonify(ok=True, message="Password saved.")


@video_shorts_bp.route("/logout")
def logout():
    session.pop("vs_user_id", None)
    session.pop("vs_brand_id", None)
    session.pop("vs_magic_link_session", None)
    session.pop("vs_password_modal_seen", None)
    session.pop("vs_password_modal_error", None)
    flash("You have been signed out.", "info")
    return redirect(url_for("video_shorts_bp.login"))


@video_shorts_bp.route("/autopilot-connect/<token>", methods=["GET"])
def redeem_youtube_connect_token(token: str):
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return render_template("vs_youtube_connect_link_status.html"), 410
    if is_internal_request():
        current_app.logger.info("Blocked YouTube-connect token redemption during admin/internal preview")
        abort(403)

    token_hash = hash_onboarding_magic_token(normalized_token)
    conn = get_db()
    try:
        ensure_onboarding_magic_links_schema(conn)
        row = conn.execute(
            """
            SELECT
                oml.id,
                CAST(oml.user_id AS VARCHAR),
                CAST(oml.autopilot_lead_id AS VARCHAR),
                oml.expires_at,
                oml.used_at,
                COALESCE(oml.purpose, ''),
                COALESCE(oml.landing, ''),
                CAST(l.brand_id AS VARCHAR)
            FROM onboarding_magic_links oml
            LEFT JOIN autopilot_leads l
              ON CAST(l.id AS VARCHAR) = CAST(oml.autopilot_lead_id AS VARCHAR)
             AND CAST(l.user_id AS VARCHAR) = CAST(oml.user_id AS VARCHAR)
            WHERE oml.token_hash = ?
            LIMIT 1
            """,
            [token_hash],
        ).fetchone()
        now = datetime.now(timezone.utc)
        expires_at = row[3] if row else None
        if expires_at and getattr(expires_at, "tzinfo", None) is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        valid_binding = bool(row and row[1] and row[2] and row[7])
        valid_contract = bool(
            row
            and str(row[5] or "") == YOUTUBE_CONNECT_TOKEN_PURPOSE
            and str(row[6] or "") == YOUTUBE_CONNECT_TOKEN_LANDING
        )
        if (
            not row
            or not valid_binding
            or not valid_contract
            or row[4]
            or not expires_at
            or expires_at < now
        ):
            return render_template("vs_youtube_connect_link_status.html"), 410
        updated = conn.execute(
            """
            UPDATE onboarding_magic_links
            SET used_at = now(),
                clicked_at = COALESCE(clicked_at, now()),
                clicked_user_agent = COALESCE(clicked_user_agent, ?),
                clicked_ip_hash = COALESCE(clicked_ip_hash, ?)
            WHERE id = ?
              AND used_at IS NULL
              AND purpose = ?
              AND landing = ?
              AND expires_at >= now()
            RETURNING id
            """,
            [
                str(request.headers.get("User-Agent") or "").strip()[:1000] or None,
                _registration_ip_hash(),
                row[0],
                YOUTUBE_CONNECT_TOKEN_PURPOSE,
                YOUTUBE_CONNECT_TOKEN_LANDING,
            ],
        )
        if not updated.fetchone():
            try:
                conn.rollback()
            except Exception:
                pass
            return render_template("vs_youtube_connect_link_status.html"), 410
        conn.commit()
        user_id = str(row[1])
        lead_id = str(row[2])
        brand_id = str(row[7])
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        current_app.logger.exception("Failed to redeem YouTube-connect token")
        return render_template("vs_youtube_connect_link_status.html"), 410
    finally:
        conn.close()

    _establish_authenticated_session(user_id=user_id, brand_id=brand_id)
    track_event(
        user_id,
        "magic_link_activated",
        metadata={"method": "youtube_connect", "autopilot_lead_id": lead_id},
    )
    record_successful_login(user_id, "youtube_connect_magic_link")
    completion_url = url_for("video_shorts_bp.autopilot_connect_complete")
    return redirect(
        url_for(
            "video_shorts_bp.youtube_authorize",
            next=completion_url,
        )
    )


@video_shorts_bp.route("/onboard/<token>", methods=["GET"])
def redeem_onboarding_magic_link(token: str):
    normalized_token = str(token or "").strip()
    if not normalized_token:
        return _render_onboarding_magic_link_status_page(status="invalid", status_code=400)
    if is_actual_admin_request():
        current_app.logger.info("Blocked onboarding magic-link redemption during an actual admin preview")
        abort(403)

    requested_intent = _normalize_service_intent(request.args.get("intent"))
    autopilot_requested = requested_intent == "autopilot"
    requested_landing = str(request.args.get("landing") or "").strip().lower()
    requested_notification = str(request.args.get("notification") or "").strip()
    requested_connect_youtube = str(request.args.get("connect_youtube") or "").strip() == "1"
    token_hash = hash_onboarding_magic_token(normalized_token)
    conn = get_db()
    needs_password_setup = False
    onboarding_autopilot_lead_id = ""
    onboarding_share_link_id = None
    onboarding_share_link_token = ""
    lead_share_link_unresolved = False
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        ensure_brand_schema(conn)
        ensure_onboarding_magic_links_schema(conn)
        row = conn.execute(
            """
            SELECT
                id,
                recipient_email,
                recipient_name,
                language,
                trial_days,
                expires_at,
                used_at,
                share_link_id,
                share_link_token
            FROM onboarding_magic_links
            WHERE token_hash = ?
            LIMIT 1
            """,
            [token_hash],
        ).fetchone()
        if not row:
            return _render_onboarding_magic_link_status_page(status="invalid", status_code=404)

        expires_at = row[5]
        if expires_at and getattr(expires_at, "tzinfo", None) is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        used_at = row[6]
        if used_at:
            return _render_onboarding_magic_link_status_page(status="used", status_code=410)
        if not expires_at or expires_at < datetime.now(timezone.utc):
            return _render_onboarding_magic_link_status_page(status="expired", status_code=410)

        recipient_email = _normalize_auth_email(row[1] or "")
        recipient_name = str(row[2] or "").strip()
        if not recipient_email:
            return _render_onboarding_magic_link_status_page(status="invalid", status_code=400)
        existing_user = _lookup_user_by_email(recipient_email)
        # Pre-provisioned autopilot leads already have a user row but deliberately
        # have no password. They get a set-password link only after conversion.
        needs_password_setup = not bool(existing_user[4] if existing_user else None)

        user_id, brand_id, created_new_user = _create_or_grant_magic_link_user(
            conn,
            recipient_email=recipient_email,
            recipient_name=recipient_name,
            existing_user_id=str(existing_user[0] or "").strip() if existing_user else None,
        )
        if autopilot_requested:
            _persist_pending_service_choice(
                conn,
                user_id=user_id,
                intent="autopilot",
                tier=15,
            )
            share_link_id = row[7]
            onboarding_share_link_id = share_link_id
            onboarding_share_link_token = str(row[8] or "").strip()
            if (
                share_link_id
                and autopilot_leads_table_ready(conn)
                and "autopilot_lead_id" in table_columns(conn, "short_share_links")
            ):
                lead_row = conn.execute(
                    """
                    SELECT l.id, l.brand_id
                    FROM onboarding_magic_links oml
                    JOIN short_share_links sl ON CAST(sl.id AS BIGINT) = CAST(oml.share_link_id AS BIGINT)
                    JOIN autopilot_leads l ON CAST(l.id AS VARCHAR) = CAST(sl.autopilot_lead_id AS VARCHAR)
                    WHERE oml.id = ?
                      AND CAST(l.user_id AS VARCHAR) = ?
                      AND lower(coalesce(l.creator_email, '')) = lower(?)
                    LIMIT 1
                    """,
                    [row[0], str(user_id), recipient_email],
                ).fetchone()
                if lead_row:
                    onboarding_autopilot_lead_id = str(lead_row[0] or "").strip()
                    brand_id = str(lead_row[1] or "").strip() or brand_id
            lead_share_link_unresolved = bool(
                (onboarding_share_link_id or onboarding_share_link_token) and not onboarding_autopilot_lead_id
            )
            if lead_share_link_unresolved:
                conn.execute(
                    """
                    UPDATE shorts_users
                    SET pending_service_intent = NULL,
                        pending_service_tier = NULL,
                        updated_at = now()
                    WHERE CAST(id AS VARCHAR) = ?
                      AND COALESCE(service_mode, '') = ''
                    """,
                    [str(user_id)],
                )
        if needs_password_setup:
            _create_password_reset_token_for_user(conn, user_id=user_id)
        updated = conn.execute(
            """
            UPDATE onboarding_magic_links
            SET used_at = now(),
                clicked_at = COALESCE(clicked_at, now()),
                clicked_user_agent = COALESCE(clicked_user_agent, ?),
                clicked_ip_hash = COALESCE(clicked_ip_hash, ?),
                user_id = ?
            WHERE id = ?
              AND used_at IS NULL
            """,
            [
                str(request.headers.get("User-Agent") or "").strip()[:1000] or None,
                _registration_ip_hash(),
                str(user_id),
                row[0],
            ],
        )
        if getattr(updated, "rowcount", -1) == 0:
            conn.rollback()
            return _render_onboarding_magic_link_status_page(status="used", status_code=410)
        conn.commit()
    except Exception:
        current_app.logger.exception("Failed to redeem onboarding magic link")
        try:
            conn.rollback()
        except Exception:
            pass
        return _render_onboarding_magic_link_status_page(status="invalid", status_code=400)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    _establish_authenticated_session(user_id=user_id, brand_id=brand_id)
    session["vs_magic_link_session"] = True
    session.pop("vs_password_modal_seen", None)
    existing_events_conn = get_db_readonly()
    try:
        existing_event_names = {
            str(row[0] or "").strip()
            for row in existing_events_conn.execute(
                """
                SELECT DISTINCT event_name
                FROM user_events
                WHERE CAST(user_id AS VARCHAR) = ?
                  AND event_name IN ('signup', 'magic_link_activated')
                """,
                [str(user_id)],
            ).fetchall()
        }
    finally:
        existing_events_conn.close()
    for event_name in _magic_link_events_to_record(
        created_new_user=created_new_user,
        existing_event_names=existing_event_names,
    ):
        track_event(user_id, event_name, metadata={"method": "magic_link"})
    record_successful_login(user_id, "magic_link")
    if autopilot_requested:
        if lead_share_link_unresolved:
            _clear_pending_service_choice()
            session.pop("vs_onboarding_autopilot_lead_id", None)
        else:
            _stash_auth_choice(intent="autopilot", tier=15)
        if onboarding_autopilot_lead_id:
            session["vs_onboarding_autopilot_lead_id"] = onboarding_autopilot_lead_id
        elif not lead_share_link_unresolved:
            session.pop("vs_onboarding_autopilot_lead_id", None)
    if autopilot_requested and onboarding_autopilot_lead_id:
        return redirect(url_for("video_shorts_bp.lead_feed_page"))
    if autopilot_requested and lead_share_link_unresolved:
        return render_template("vs_lead_magic_link_unavailable.html"), 410
    if autopilot_requested and requested_landing != "my_videos":
        return redirect(url_for("video_shorts_bp.social_connect"))
    my_videos_args = {}
    if requested_notification:
        my_videos_args["notification"] = requested_notification
    if requested_connect_youtube:
        my_videos_args["connect_youtube"] = "1"
    return redirect(url_for("video_shorts_bp.my_videos_page", **my_videos_args))


@video_shorts_bp.route("/profile", methods=["GET", "POST"])
def profile():
    user = _current_user()
    if not user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))

    conn = get_db()
    ensure_storage_user_schema(conn)
    ensure_auth_user_schema(conn)
    ensure_brand_schema(conn)
    raw_timezone_row = conn.execute(
        "SELECT time_zone FROM shorts_users WHERE id = ?",
        [user["id"]],
    ).fetchone()
    stored_time_zone = (raw_timezone_row[0] or "").strip() if raw_timezone_row and raw_timezone_row[0] else ""
    brands = list_user_brands(conn, user["id"])
    current_brand = getattr(g, "vs_current_brand", None)
    export_resolution = resolve_export_resolution(user["id"], conn=conn)

    if request.method == "POST":
        form_type = request.form.get("form_type")
        is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        explicit_time_zone = (request.form.get("time_zone") or "").strip()
        valid_timezones = {value for value, _ in TIMEZONE_OPTIONS}
        timezone_only_update = bool(explicit_time_zone) and form_type in {None, "", "profile"}
        if timezone_only_update and is_xhr:
            browser_time_zone = (request.form.get("browser_time_zone") or "").strip()
            time_zone = explicit_time_zone
            if time_zone not in valid_timezones:
                time_zone = browser_time_zone if browser_time_zone in valid_timezones else DEFAULT_TIME_ZONE
            conn.execute(
                "UPDATE shorts_users SET time_zone = ?, updated_at = now() WHERE id = ?",
                [time_zone, user["id"]],
            )
            conn.commit()
            user["time_zone"] = time_zone
            g.vs_current_user = user
            return jsonify(
                {
                    "success": True,
                    "time_zone": time_zone,
                    "time_zone_label": TIMEZONE_LABELS.get(time_zone, time_zone),
                    "message": "Time zone updated.",
                }
            )
        if form_type == "profile":
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip()
            time_zone = (request.form.get("time_zone") or "").strip()
            browser_time_zone = (request.form.get("browser_time_zone") or "").strip()
            if time_zone not in valid_timezones:
                time_zone = browser_time_zone if browser_time_zone in valid_timezones else DEFAULT_TIME_ZONE
            if not name:
                flash("Please enter your name.", "warning")
            else:
                conn.execute(
                    "UPDATE shorts_users SET name = ?, email = ?, time_zone = ?, updated_at = now() WHERE id = ?",
                    [name, email or None, time_zone, user["id"]],
                )
                conn.commit()
                user["name"] = name
                user["email"] = email
                user["time_zone"] = time_zone
                g.vs_current_user = user
                flash("Profile updated.", "success")
            return redirect(url_for("video_shorts_bp.profile"))
        elif form_type == "password":
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_password") or ""
            db_row = conn.execute(
                "SELECT password_hash FROM shorts_users WHERE id = ?",
                [user["id"]],
            ).fetchone()
            existing_hash = db_row[0] if db_row else None
            if existing_hash and not check_password_hash(existing_hash, current_pw):
                flash("Current password is incorrect.", "danger")
            elif len(new_pw) < 8:
                flash("New password must be at least 8 characters.", "warning")
            elif new_pw != confirm_pw:
                flash("New passwords do not match.", "warning")
            else:
                conn.execute(
                    "UPDATE shorts_users SET password_hash = ?, updated_at = now() WHERE id = ?",
                    [generate_password_hash(new_pw), user["id"]],
                )
                conn.commit()
                flash("Password updated.", "success")
            conn.close()
            return redirect(url_for("video_shorts_bp.profile"))

    conn.close()
    return render_template(
        "shorts_profile.html",
        profile_user=user,
        brands=brands,
        current_brand=current_brand,
        timezones=TIMEZONE_OPTIONS,
        selected_timezone=stored_time_zone,
        has_explicit_timezone=bool(stored_time_zone),
        export_resolution_effective=export_resolution.resolution,
        export_resolution_eligible=export_resolution.eligible,
        export_quality_label=export_quality_label(
            export_resolution.override or export_resolution.resolution,
            audience="user",
            resolved_value=export_resolution.resolution,
        ),
    )


@video_shorts_bp.context_processor
def inject_current_user():
    current_user = _current_user()
    return {
        "vs_current_user": current_user,
        "vs_password_setup_available": bool(
            current_user
            and not _is_guest_user(current_user)
            and not current_user.get("has_password")
            and not current_user.get("has_google_login")
        ),
        "vs_current_brand": _current_brand(),
        "vs_brands": getattr(g, "vs_brands", []),
        "vs_google_oauth_available": _google_oauth_enabled(),
        "vs_turnstile_enabled": turnstile_enabled(),
        "vs_turnstile_site_key": turnstile_site_key(),
        "vs_youtube_reauth_required": _youtube_reauth_required(),
        "vs_overview_quota": _load_overview_quota_context(),
        "vs_onboarding": _build_onboarding_context(),
        "vs_service_mode": _build_service_mode_context(),
        "vs_ga4_events_enabled": client_ga4_events_enabled(current_user),
        "vs_pending_ga4_events": pop_client_ga4_events(),
        **_build_admin_nav_context(),
    }


def _load_overview_quota_context() -> dict:
    context = {
        "active": False,
        "until": None,
        "until_utc": None,
        "until_pst": None,
        "last_error_code": None,
        "last_error_reason": None,
        "last_error_message": None,
        "last_error_domain": None,
        "last_error_at": None,
        "last_error_at_utc": None,
        "last_error_at_pst": None,
        "ttl_minutes": SHORTS_OVERVIEW_STATS_TTL_MINUTES,
        "max_videos": SHORTS_OVERVIEW_STATS_MAX_VIDEOS,
        "cooldown_hours": SHORTS_OVERVIEW_QUOTA_COOLDOWN_HOURS,
        "cache_last_fetched_at": None,
        "cache_last_fetched_utc": None,
        "cache_last_fetched_pst": None,
    }
    try:
        conn = get_db_readonly()
    except Exception as exc:
        logger.warning("Video shorts quota DB unavailable while building template context: %s", exc)
        return context
    try:
        state = get_shorts_overview_quota_state(conn)
        context.update(state)
    except Exception:
        pass
    finally:
        conn.close()
    return context


def _youtube_reauth_required() -> bool:
    try:
        current_user = _current_user() or {}
        return is_reauth_required(current_user.get("id"))
    except Exception:
        return False
def _google_oauth_enabled():
    return bool(GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET)

def _google_oauth_scopes():
    scopes = [scope for scope in GOOGLE_OAUTH_SCOPES if scope]
    if not scopes:
        scopes = [
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/userinfo.profile",
        ]
    return scopes

def _build_google_flow(state=None):
    if not _google_oauth_enabled():
        raise RuntimeError("Google OAuth is not configured")
    redirect_uri = GOOGLE_OAUTH_REDIRECT_URI or url_for(
        "video_shorts_bp.google_oauth_callback", _external=True
    )
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
        scopes=_google_oauth_scopes(),
        state=state,
    )
    flow.redirect_uri = redirect_uri
    return flow
@video_shorts_bp.route("/login/google")
def google_login():
    if not _google_oauth_enabled():
        flash("Google sign-in is not configured.", "warning")
        return redirect(url_for("video_shorts_bp.login"))
    choice = _current_auth_choice(include_request_values=True)
    if choice["intent"] or choice["plan_id"]:
        _stash_auth_choice(
            intent=str(choice["intent"] or ""),
            tier=choice["tier"],
            plan_id=str(choice["plan_id"] or ""),
            offer=str(choice["offer"] or ""),
        )
    flow = _build_google_flow()
    authorization_url, state = flow.authorization_url(prompt="consent")
    session["google_oauth_state"] = state
    session["google_oauth_code_verifier"] = flow.code_verifier
    action = _normalize_guest_resume_action(request.args.get("action"))
    clip = _normalize_guest_resume_clip(request.args.get("clip"))
    session["google_login_next"] = (
        _normalize_next_url(request.args.get("next"))
        or (pending_free_tool_landing_path() if not action and not clip else "")
        or url_for("video_shorts_bp.my_videos_page")
    )
    session["google_login_action"] = action
    session["google_login_clip"] = clip
    link_source = str(request.args.get("link") or "").strip().lower()
    current_user = _current_user()
    if link_source in {"welcome_card", "password_modal"} and current_user and not _is_guest_user(current_user):
        session["google_link_source"] = link_source
        session["google_link_user_id"] = str(current_user.get("id") or "")
        session["google_link_email"] = _normalize_auth_email(
            current_user.get("email") or current_user.get("username") or ""
        )
        session["google_link_brand_id"] = str(current_brand_id() or "")
    else:
        for key in ("google_link_source", "google_link_user_id", "google_link_email", "google_link_brand_id"):
            session.pop(key, None)
    return redirect(authorization_url)


def _redirect_youtube_oauth_result(next_url: str, *, connected: bool):
    next_path = urlparse(str(next_url or "")).path.rstrip("/")
    if next_path.endswith("/autopilot-connect/complete"):
        return redirect(
            url_for(
                "video_shorts_bp.autopilot_connect_complete",
                status="connected" if connected else "failed",
            )
        )
    return redirect(next_url)


@video_shorts_bp.route("/login/google/callback")
def google_oauth_callback():
    incoming_state = request.args.get("state")
    if oauth_state_exists(platform="youtube", nonce=incoming_state):
        current_user = getattr(g, "vs_current_user", None)
        if not current_user:
            flash("YouTube bağlantısı için giriş yapın.", "danger")
            return redirect(url_for("video_shorts_bp.login", next=request.url))
        try:
            oauth_state = consume_oauth_state(
                platform="youtube", nonce=incoming_state, current_user=current_user
            )
        except OAuthStateError:
            flash("YouTube OAuth verification failed.", "danger")
            return redirect(url_for("video_shorts_bp.social_connect"))
        next_url = _normalize_next_url(oauth_state.get("next_url")) or url_for(
            "video_shorts_bp.social_connect"
        )
        error = request.args.get("error")
        if error:
            flash(f"YouTube OAuth hatası: {error}", "danger")
            return _redirect_youtube_oauth_result(next_url, connected=False)

        flow = build_oauth_flow(state=incoming_state)
        saved_code_verifier = oauth_state.get("code_verifier")
        if not saved_code_verifier:
            flash("YouTube sign-in session expired. Please try again.", "warning")
            return _redirect_youtube_oauth_result(next_url, connected=False)
        flow.code_verifier = saved_code_verifier
        try:
            flow.fetch_token(authorization_response=request.url)
        except Exception as exc:
            current_app.logger.warning("Failed to fetch YouTube OAuth token.")
            flash("YouTube OAuth sonucu alınamadı.", "danger")
            return _redirect_youtube_oauth_result(next_url, connected=False)

        credentials = flow.credentials
        refresh_token = credentials.refresh_token
        if not refresh_token:
            flash("YouTube OAuth işleminden refresh token elde edilemedi.", "warning")
            return _redirect_youtube_oauth_result(next_url, connected=False)

        try:
            channel_identity = get_channel_identity_from_credentials(credentials)
            store_refresh_token(
                refresh_token,
                scopes=granted_scopes_from_flow(flow),
                user_id=oauth_state["owner_user_id"],
                brand_id=oauth_state["brand_id"],
                youtube_channel_id=channel_identity["youtube_channel_id"],
                channel_title=channel_identity["channel_title"],
            )
        except YouTubeTokenStoreError as exc:
            flash(str(exc), "danger")
            return _redirect_youtube_oauth_result(next_url, connected=False)
        except Exception:
            current_app.logger.warning("Could not verify the authenticated YouTube channel.")
            flash("Could not verify the connected YouTube channel.", "danger")
            return _redirect_youtube_oauth_result(next_url, connected=False)
        try:
            activation_result = activate_pending_yes_lead_after_youtube_oauth(
                user_id=oauth_state["owner_user_id"],
                brand_id=oauth_state["brand_id"],
                current_user_context=(
                    current_user
                    if str(current_user.get("id") or "") == str(oauth_state["owner_user_id"])
                    else None
                ),
            )
            current_app.logger.info(
                "Post-YouTube OAuth Autopilot activation user_id=%s brand_id=%s result=%s",
                oauth_state["owner_user_id"],
                oauth_state["brand_id"],
                activation_result,
            )
        except Exception:
            current_app.logger.exception(
                "Post-YouTube OAuth Autopilot activation failed user_id=%s brand_id=%s",
                oauth_state["owner_user_id"],
                oauth_state["brand_id"],
            )
        track_event(oauth_state["owner_user_id"], "channel_connected", platform="youtube")
        flash("YouTube connection saved; you can upload videos to YouTube later.", "success")
        return _redirect_youtube_oauth_result(next_url, connected=True)

    if not _google_oauth_enabled():
        flash("Google sign-in is disabled.", "warning")
        return redirect(url_for("video_shorts_bp.login"))
    state = session.get("google_oauth_state")
    if not state or state != request.args.get("state"):
        flash("Google authentication failed.", "danger")
        return redirect(url_for("video_shorts_bp.login"))
    flow = _build_google_flow(state=state)
    code_verifier = session.get("google_oauth_code_verifier")
    if not code_verifier:
        flash("Google sign-in session expired. Please try again.", "warning")
        return redirect(url_for("video_shorts_bp.google_login", next=_normalize_next_url(session.get("google_login_next", request.args.get("next")))))
    flow.code_verifier = code_verifier
    try:
        flow.fetch_token(authorization_response=request.url)
    except Exception as exc:
        current_app.logger.exception("Failed to fetch Google token: %s", exc)
        flash("Google sign-in failed.", "danger")
        return redirect(url_for("video_shorts_bp.login"))
    session.pop("google_oauth_code_verifier", None)
    creds = flow.credentials
    try:
        idinfo = id_token.verify_oauth2_token(
            creds.id_token,
            google_requests.Request(),
            GOOGLE_OAUTH_CLIENT_ID,
        )
    except Exception as exc:
        current_app.logger.exception("Invalid Google ID token: %s", exc)
        flash("Unable to verify Google identity.", "danger")
        return redirect(url_for("video_shorts_bp.login"))
    google_sub = idinfo.get("sub")
    email = (idinfo.get("email") or "").lower()
    name = idinfo.get("name") or (email.split("@")[0] if email else "")
    if not google_sub or not email:
        flash("Could not read email from Google account.", "danger")
        return redirect(url_for("video_shorts_bp.login"))

    google_link_source = str(session.pop("google_link_source", "") or "").strip().lower()
    google_link_user_id = str(session.pop("google_link_user_id", "") or "").strip()
    google_link_email = _normalize_auth_email(session.pop("google_link_email", "") or "")
    google_link_brand_id = str(session.pop("google_link_brand_id", "") or "").strip()
    if google_link_source in {"welcome_card", "password_modal"}:
        link_event_source = "modal" if google_link_source == "password_modal" else "welcome_card"
        link_return_url = url_for("video_shorts_bp.my_videos_page", setup_password="1")
        current_user = _current_user()
        if not current_user or str(current_user.get("id") or "").strip() != google_link_user_id:
            session["vs_password_modal_error"] = "Your sign-in session changed. Please try linking Google again."
            return redirect(link_return_url)
        if _normalize_auth_email(email) != google_link_email:
            session["vs_password_modal_error"] = "That Google account uses a different email. Choose the Google account that matches your Minti Studio email."
            return redirect(link_return_url)
        conn = get_db()
        try:
            ensure_storage_user_schema(conn)
            ensure_auth_user_schema(conn)
            conflict = conn.execute(
                "SELECT CAST(id AS VARCHAR) FROM shorts_users WHERE google_sub = ? AND CAST(id AS VARCHAR) <> CAST(? AS VARCHAR) LIMIT 1",
                [google_sub, google_link_user_id],
            ).fetchone()
            if conflict:
                session["vs_password_modal_error"] = "That Google account is already linked to another Minti Studio account."
                return redirect(link_return_url)
            updated = conn.execute(
                """
                UPDATE shorts_users
                SET google_sub = ?, email_verified = TRUE,
                    email_verified_at = COALESCE(email_verified_at, now()),
                    email_verification_token_hash = NULL,
                    email_verification_expires_at = NULL,
                    updated_at = now()
                WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
                  AND lower(COALESCE(email, username, '')) = lower(?)
                """,
                [google_sub, google_link_user_id, google_link_email],
            )
            if getattr(updated, "rowcount", 1) == 0:
                conn.rollback()
                session["vs_password_modal_error"] = "Google could not be linked to this account."
                return redirect(link_return_url)
            conn.commit()
        except Exception:
            conn.rollback()
            current_app.logger.exception("Password-modal Google link failed user_id=%s", google_link_user_id)
            session["vs_password_modal_error"] = "Google could not be linked to this account."
            return redirect(link_return_url)
        finally:
            conn.close()
        _establish_authenticated_session(user_id=google_link_user_id, brand_id=google_link_brand_id or None)
        track_event(
            google_link_user_id,
            "google_linked",
            metadata={"source": link_event_source, "is_internal": bool(is_internal_request())},
        )
        record_successful_login(google_link_user_id, "google")
        return redirect(url_for("video_shorts_bp.my_videos_page", password_saved="google"))

    guest_user_id, guest_brand_id = _current_guest_session_ids()
    conn = get_db()
    ensure_storage_user_schema(conn)
    ensure_auth_user_schema(conn)
    created_new_user = False
    row = conn.execute(
        """
        SELECT CAST(id AS VARCHAR)
        FROM shorts_users
        WHERE google_sub = ?
           OR lower(email) = ?
        ORDER BY google_sub IS NULL DESC
        LIMIT 1
        """,
        [google_sub, email],
    ).fetchone()
    if row:
        user_id = row[0]
        conn.execute(
            """
            UPDATE shorts_users
            SET google_sub = ?,
                email_verified = TRUE,
                email_verified_at = COALESCE(email_verified_at, now()),
                email_verification_token_hash = NULL,
                email_verification_expires_at = NULL,
                updated_at = now()
            WHERE id = ?
            """,
            [google_sub, user_id],
        )
        persisted_choice = _current_auth_choice()
        if persisted_choice["intent"]:
            _persist_pending_service_choice(
                conn,
                user_id=user_id,
                intent=str(persisted_choice["intent"]),
                tier=persisted_choice["tier"],
            )
        ensure_brand_schema(conn)
        brand_for_claim = ensure_brand_for_user(conn, user_id=user_id, user_name=name or email)
        if guest_user_id and guest_user_id != user_id:
            claim_result = claim_guest_into(
                conn,
                target_user_id=user_id,
                guest_user_id=guest_user_id,
                target_brand_id=(brand_for_claim or {}).get("id"),
            )
            if claim_result.get("claimed"):
                track_free_tool_event(
                    "free_tool_claim",
                    current_user={"id": user_id, "email": email},
                    status="existing_account",
                    metadata=_free_tool_claim_metadata(mode=claim_result.get("mode"), method="google"),
                )
        sync_pending_free_tool_video_after_auth(conn, user_id)
        conn.commit()
    else:
        if not _signups_enabled():
            conn.close()
            _log_signup_refusal(method="google_oauth", email=email, source="google_callback_create")
            flash(_signup_disabled_message(), "warning")
            return redirect(url_for("video_shorts_bp.register"))
        user_id = guest_user_id or str(uuid4())
        created_new_user = True
        if guest_user_id:
            conn.execute(
                """
                UPDATE shorts_users
                SET username = ?,
                    name = ?,
                    email = ?,
                    google_sub = ?,
                    role = 'member',
                    plan_id = ?,
                    email_verified = TRUE,
                    email_verified_at = COALESCE(email_verified_at, now()),
                    email_verification_token_hash = NULL,
                    email_verification_expires_at = NULL,
                    pending_service_intent = ?,
                    pending_service_tier = ?,
                    pricing_offer = CASE
                        WHEN pricing_offer IS NULL
                         AND COALESCE(service_mode, '') = ''
                         AND NULLIF(trim(COALESCE(stripe_subscription_id, '')), '') IS NULL
                        THEN ? ELSE pricing_offer END,
                    service_mode = COALESCE(NULLIF(service_mode, ''), 'self'),
                    service_mode_chosen_at = COALESCE(service_mode_chosen_at, now()),
                    onboarding_dismissed = TRUE,
                    is_guest = FALSE,
                    updated_at = now()
                WHERE CAST(id AS VARCHAR) = ?
                """,
                [
                    email,
                    name or _email_local_name(email),
                    email,
                    google_sub,
                    DEFAULT_USER_PLAN_ID,
                    session.get("vs_pending_service_intent") or None,
                    _normalize_service_tier(session.get("vs_pending_service_tier")),
                    normalize_pricing_offer(session.get("vs_pending_pricing_offer")) or None,
                    user_id,
                ],
            )
        else:
            conn.execute(
                """
                INSERT INTO shorts_users (
                    id, username, name, email, google_sub, role, plan_id, email_verified, email_verified_at,
                    pending_service_intent, pending_service_tier, pricing_offer, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'member', ?, TRUE, now(), ?, ?, ?, now())
                """,
                [
                    user_id,
                    email,
                    name or email,
                    email,
                    google_sub,
                    DEFAULT_USER_PLAN_ID,
                    session.get("vs_pending_service_intent") or None,
                    _normalize_service_tier(session.get("vs_pending_service_tier")),
                    normalize_pricing_offer(session.get("vs_pending_pricing_offer")) or None,
                ],
            )
        sync_pending_free_tool_video_after_auth(conn, user_id)
        conn.commit()
    ensure_brand_schema(conn)
    brand = ensure_brand_for_user(conn, user_id=user_id, user_name=name or _email_local_name(email))
    if guest_user_id and guest_user_id == user_id:
        _rename_guest_default_brand_after_claim(
            conn,
            user_id=user_id,
            brand_id=str((brand or {}).get("id") or ""),
            fallback_email=email,
        )
        _reset_guest_export_usage_on_claim(conn, user_id=user_id)
        track_free_tool_event(
            "free_tool_claim",
            current_user={"id": user_id, "email": email},
            status="new_account",
            metadata=_free_tool_claim_metadata(mode="in_place", method="google"),
        )
        conn.commit()
    conn.close()
    if created_new_user:
        track_event(user_id, "signup", metadata={"method": "google"})
        queue_client_ga4_event(
            "sign_up",
            {"method": "google"},
            current_user={"id": user_id, "email": email, "username": email, "role": "member"},
        )
        try:
            send_membership_activated_emails(user_id=user_id, signup_method="Google")
        except Exception:
            logger.exception("Membership activation email orchestration failed after Google signup for user=%s", user_id)
    _establish_authenticated_session(
        user_id=user_id,
        brand_id=(brand or {}).get("id"),
    )
    record_successful_login(user_id, "google")
    flash("Signed in with Google.", "success")
    nxt = _normalize_next_url(session.pop("google_login_next", None)) or url_for("video_shorts_bp.my_videos_page")
    action = _normalize_guest_resume_action(session.pop("google_login_action", ""))
    clip = _normalize_guest_resume_clip(session.pop("google_login_clip", ""))
    return redirect(_append_resume_params(nxt, action=action, clip=clip))


@video_shorts_bp.route("/brands/switch", methods=["POST"])
def switch_brand():
    current_user = _current_user()
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))
    brand_id = (request.form.get("brand_id") or "").strip()
    brand = set_default_brand_for_user(current_user["id"], brand_id)
    if not brand:
        flash("Brand not found.", "warning")
    else:
        session["vs_brand_id"] = brand["id"]
        flash(f"{brand['name']} is now active and default.", "success")
    nxt = _normalize_next_url(request.form.get("next")) or request.referrer or url_for("video_shorts_bp.channels_page")
    return redirect(nxt)


@video_shorts_bp.route("/brands/default", methods=["POST"])
def set_default_brand():
    current_user = _current_user()
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))
    brand_id = (request.form.get("brand_id") or "").strip()
    brand = set_default_brand_for_user(current_user["id"], brand_id)
    if not brand:
        flash("Brand not found.", "warning")
    else:
        session["vs_brand_id"] = brand["id"]
        flash(f"{brand['name']} is now your default brand.", "success")
    nxt = _normalize_next_url(request.form.get("next")) or request.referrer or url_for("video_shorts_bp.channels_page")
    return redirect(nxt)


@video_shorts_bp.route("/account")
def account_page():
    current_user = _current_user()
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))
    billing_user = load_billing_user_state(current_user["id"], refresh_live=True)
    has_managed_subscription = user_has_managed_subscription(billing_user)

    account_items = [
        {
            "title": "Profile & Brands",
            "subtitle": "Update profile and account details",
            "meta": "Your name, email, password, time zone — and the brands you switch between.",
            "icon": "manage_accounts",
            "href": url_for("video_shorts_bp.profile"),
        },
        {
            "title": "Connections",
            "subtitle": "Manage your publishing accounts",
            "meta": (
                "Connect and manage YouTube, Instagram, TikTok and Facebook for publishing."
                if tiktok_enabled()
                else "Connect and manage YouTube, Instagram and Facebook for publishing."
            ),
            "icon": "public",
            "href": url_for("video_shorts_bp.social_connect"),
        },
        {
            "title": "Plan & Storage",
            "subtitle": "Review your usage and upgrade anytime",
            "meta": "Your plan, exports, transcription minutes and storage — upgrade anytime.",
            "icon": "workspace_premium",
            "href": url_for("video_shorts_bp.shorts_storage_plans"),
        },
    ]
    if has_managed_subscription:
        account_items.append(
            {
                "title": "Manage Subscription",
                "subtitle": "Open Stripe Billing Portal",
                "meta": "Change plans, update billing, or cancel your subscription in Stripe.",
                "icon": "credit_card",
                "href": url_for("video_shorts_bp.billing_portal"),
            }
        )
    return render_template("shorts_account.html", account_items=account_items)


@video_shorts_bp.route("/onboarding/dismiss", methods=["POST"])
def dismiss_onboarding():
    current_user = _current_user()
    if not current_user:
        return {"ok": False}, 401
    conn = get_db()
    try:
        ensure_storage_user_schema(conn)
        ensure_auth_user_schema(conn)
        _ensure_onboarding_flag_column(conn)
        conn.execute(
            "UPDATE shorts_users SET onboarding_dismissed = TRUE, updated_at = now() WHERE id = ?",
            [current_user["id"]],
        )
        conn.commit()
    finally:
        conn.close()
    current_user["onboarding_dismissed"] = True
    return {"ok": True}


@video_shorts_bp.route("/onboarding/service-mode", methods=["POST"])
def save_service_mode_choice():
    current_user = _current_user()
    if not current_user:
        return {"ok": False, "error": "auth_required"}, 401
    payload = request.get_json(silent=True) or request.form
    service_mode = _normalize_service_intent((payload or {}).get("service_mode"))
    if service_mode not in SERVICE_MODE_VALUES:
        return {"ok": False, "error": "invalid_service_mode"}, 400
    if service_mode == "autopilot":
        active_brand_id = str(current_brand_id() or "").strip()
        conn = get_db_readonly()
        try:
            pending_lead = _pending_yes_lead_for_youtube_activation(
                conn,
                user_id=str(current_user.get("id") or ""),
                brand_id=active_brand_id,
            ) if active_brand_id else None
        finally:
            conn.close()
        if pending_lead and not has_refresh_token(current_user.get("id"), brand_id=active_brand_id):
            return {
                "ok": False,
                "error": "youtube_connection_required",
                "message": "Connect your YouTube channel to start Autopilot. Your free month starts when it connects.",
                "connect_url": url_for(
                    "video_shorts_bp.youtube_authorize",
                    next="/autopilot-connect/complete",
                ),
            }, 409
    onboarding_autopilot_lead_id = str(session.get("vs_onboarding_autopilot_lead_id") or "").strip()
    was_autopilot = str(current_user.get("service_mode") or "").strip().lower() == "autopilot"
    activation_source = str((payload or {}).get("activation_source") or "").strip().lower()
    lead_activation = (
        service_mode == "autopilot"
        and not was_autopilot
        and activation_source == "lead_feed"
        and (
            bool(onboarding_autopilot_lead_id)
            or str(current_user.get("pending_service_intent") or "").strip().lower() == "autopilot"
        )
    )
    result = apply_service_mode(
        current_user["id"],
        service_mode,
        onboarding_autopilot_lead_id=onboarding_autopilot_lead_id,
        activation_source=activation_source or "first_login_modal",
        current_user_context=current_user,
    )
    result["autopilot_started"] = bool(
        service_mode == "autopilot"
        and not was_autopilot
        and result.get("activation_applied")
    )
    _clear_pending_service_choice()
    session.pop("vs_onboarding_autopilot_lead_id", None)
    if lead_activation:
        session["vs_show_autopilot_confirmation"] = True
    return result


@video_shorts_bp.route("/brands")
def brands_page():
    return redirect(url_for("video_shorts_bp.profile"))


@video_shorts_bp.route("/brands/create", methods=["POST"])
def create_brand():
    current_user = _current_user()
    if not current_user:
        return redirect(url_for("video_shorts_bp.login", next=request.url))
    name = (request.form.get("name") or "").strip()
    if not name:
        flash("Brand name is required.", "warning")
        return redirect(request.referrer or url_for("video_shorts_bp.channels_page"))
    conn = get_db()
    try:
        ensure_brand_schema(conn)
        existing = conn.execute(
            """
            SELECT id
            FROM shorts_brands
            WHERE owner_user_id = ? AND lower(name) = lower(?)
            LIMIT 1
            """,
            [current_user["id"], name],
        ).fetchone()
        if existing:
            session["vs_brand_id"] = existing[0]
            conn.execute(
                "UPDATE shorts_users SET last_brand_id = ?, updated_at = now() WHERE id = ?",
                [existing[0], current_user["id"]],
            )
            conn.commit()
            flash("That brand already exists, so it was made active.", "info")
        else:
            brand = create_brand_record(conn, user_id=current_user["id"], name=name, make_default=False)
            session["vs_brand_id"] = brand["id"]
            flash("Brand created.", "success")
    finally:
        conn.close()
    return redirect(request.referrer or url_for("video_shorts_bp.channels_page"))


@video_shorts_bp.route("/privacy")
def privacy_page():
    base_url = (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")
    return render_template("vs_privacy.html", canonical_url=f"{base_url}{url_for('video_shorts_bp.privacy_page')}")


@video_shorts_bp.route("/data-deletion")
def data_deletion_page():
    base_url = (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")
    return render_template("vs_data_deletion.html", canonical_url=f"{base_url}{url_for('video_shorts_bp.data_deletion_page')}")


@video_shorts_bp.route("/terms")
def terms_page():
    base_url = (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")
    return render_template("vs_terms.html", canonical_url=f"{base_url}{url_for('video_shorts_bp.terms_page')}")


@video_shorts_bp.route("/contact", methods=["GET", "POST"])
def contact_page():
    form_data = {
        "name": "",
        "email": "",
        "message": "",
    }
    error = ""
    success = False
    status_code = 200

    if request.method == "POST":
        form_data = {
            "name": (request.form.get("name") or "").strip(),
            "email": _normalize_auth_email(request.form.get("email") or ""),
            "message": (request.form.get("message") or "").strip(),
        }
        allowed, _retry_after = check_rate_limits(
            "contact-form",
            _rate_limit_key(form_data["email"]),
            CONTACT_RATE_LIMITS,
        )
        if not allowed:
            error = "Too many attempts. Please try again later."
            status_code = 429
        elif not form_data["name"] or not form_data["email"] or not form_data["message"]:
            error = "Please fill in all fields."
            status_code = 400
        elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form_data["email"]):
            error = "Please enter a valid email address."
            status_code = 400
        elif not _verify_turnstile_or_fail():
            error = "Verification failed. Please try again."
            status_code = 400
        else:
            try:
                send_contact_email(
                    name=form_data["name"],
                    email=form_data["email"],
                    message=form_data["message"],
                )
            except Exception:
                logger.exception("Contact form send failed for %s", form_data["email"])
                error = "We couldn't send your message right now. Please try again."
                status_code = 502
            else:
                success = True
                form_data = {"name": "", "email": "", "message": ""}

    return (
        render_template(
            "vs_contact.html",
            contact_form=form_data,
            contact_error=error,
            contact_success=success,
        ),
        status_code,
    )
