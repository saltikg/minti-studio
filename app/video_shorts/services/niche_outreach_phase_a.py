"""Read-safe reporting and explicit Phase-A writes for a niche outreach cohort.

This module never schedules or sends outreach.  It imports a reviewed niche pool,
records exclusions, reuses the discovery ICP gate, and stores public-source contact
evidence for a later, separately approved sending phase.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import requests

from app.video_shorts.config import OUTREACH_MAX_SUBS
from app.video_shorts.services.apify_enrich import apify_trakk_enrich
from app.video_shorts.services.db import table_columns
from app.video_shorts.services.niches import final_niche_pool, load_niche_snapshot
from app.video_shorts.services.outreach_email_send import is_recipient_declined
from app.video_shorts.services.outreach_reporting import outreach_account_filter_sql


COHORT_TABLE = "outreach_niche_cohort"
DEFAULT_NICHE_SLUG = "menopause_hormones"
DEFAULT_SOURCE = "niche_pool:menopause"
PUBLIC_EMAIL_RE = re.compile(r"^[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,63}$", re.I)
ROLE_LOCAL_PARTS = {
    "admin", "appointments", "booking", "business", "care", "clinic", "contact",
    "hello", "help", "info", "office", "podcast", "press", "reception", "sales",
    "support", "team",
}
VALID_PROVIDER_STATES = {"valid", "verified", "deliverable", "safe", "accept_all"}
INVALID_PROVIDER_STATES = {"invalid", "undeliverable", "disposable", "rejected", "do_not_send"}
ACTIVE_SCHEDULE_STATUSES = {"scheduled", "processing"}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _md(value: Any) -> str:
    return _clean(value).replace("|", "\\|")


def _json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item or "").strip()]
    if not value:
        return []
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return [str(item) for item in parsed if str(item or "").strip()] if isinstance(parsed, list) else []


def _json_sql(conn, placeholder: str = "?") -> str:
    return f"CAST({placeholder} AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else placeholder


def require_cohort_schema(conn) -> None:
    required = {
        "niche_slug", "youtube_channel_id", "autopilot_lead_id", "source",
        "snapshot_date", "niche_rank", "subscriber_count", "channel_name",
        "created_new_lead", "email_source_type", "email_source_url",
        "email_note", "email_verification", "email_role", "is_generic_email", "mx_valid",
        "enrichment_status", "quality_fit", "quality_score", "quality_reason",
        "quality_gate_source", "longform_last_60d", "last_upload_at",
        "exclusion_reasons", "ready", "created_at", "updated_at",
    }
    columns = table_columns(conn, COHORT_TABLE)
    missing = sorted(required - columns)
    if missing:
        raise RuntimeError(
            "Phase-A cohort migration is missing columns: " + ", ".join(missing)
        )


def ranked_niche_pool(conn, niche_slug: str = DEFAULT_NICHE_SLUG) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    niche, rows = load_niche_snapshot(conn, niche_slug)
    if not niche:
        raise RuntimeError(f"Niche not found: {niche_slug}")
    pool = final_niche_pool(rows, clinicians_only=False, niche=niche)
    pool.sort(key=lambda row: (-(int(row.get("subscriber_count") or -1)), _clean(row.get("title")).casefold()))
    previous_subscribers: int | None = None
    current_rank = 0
    for index, row in enumerate(pool, start=1):
        subscribers = int(row.get("subscriber_count") or 0)
        if subscribers != previous_subscribers:
            current_rank = index
            previous_subscribers = subscribers
        row["niche_rank"] = current_rank
    return niche, pool


def _discovery_by_channel(conn, channel_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not channel_ids or not table_columns(conn, "discovery_leads"):
        return {}
    placeholders = ", ".join("?" for _ in channel_ids)
    result = conn.execute(
        f"""
        SELECT youtube_channel_id, channel_title, channel_url, channel_description,
               creator_name, creator_email, email_source, email_source_url,
               email_validation, email_validation_scope, email_role, is_generic_email,
               icp_fit, icp_reason, longform_last_60d, shorts_last_15d,
               last_upload_at, sweetspot_score, best_source_video_minutes, raw_json
        FROM discovery_leads
        WHERE youtube_channel_id IN ({placeholders})
        """,
        channel_ids,
    )
    names = [str(item[0]) for item in (result.description or [])]
    return {
        _clean(row[0]): dict(zip(names, row))
        for row in result.fetchall()
        if _clean(row[0])
    }


def _public_evidence_url(
    source_url: Any,
    source_type: Any,
    channel_url: str,
    source_video_id: Any = "",
) -> str:
    url = _clean(source_url)
    kind = _clean(source_type).lower()
    if not url and kind == "video_desc" and _clean(source_video_id):
        url = f"https://www.youtube.com/watch?v={_clean(source_video_id)}"
    elif not url and any(marker in kind for marker in ("description", "_desc", "youtube", "about")):
        url = channel_url
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    lowered_path = parsed.path.lower()
    if any(marker in lowered_path for marker in ("/login", "/signin", "/captcha", "/auth/")):
        return ""
    return url


def _is_public_evidence_page(source_url: Any) -> bool:
    url = _public_evidence_url(source_url, "public_page", "")
    if not url:
        return False
    hostname = (urlparse(url).hostname or "").lower()
    return not (
        hostname == "apify.com"
        or hostname.endswith(".apify.com")
        or hostname == "trakk.io"
        or hostname.endswith(".trakk.io")
    )


def _is_out_of_scope_size(subscriber_count: Any) -> bool:
    try:
        return int(subscriber_count or 0) > OUTREACH_MAX_SUBS
    except (TypeError, ValueError):
        return False


def _is_ready(
    reasons: list[str], enrichment_status: Any, email_verification: Any, quality_fit: Any
) -> bool:
    return (
        not reasons
        and _clean(enrichment_status).lower() == "verified"
        and _clean(email_verification) in VALID_PROVIDER_STATES.union({"mx_valid"})
        and bool(quality_fit)
    )


def _email_role(email: str, provider_role: Any = "") -> tuple[str, bool]:
    role = _clean(provider_role).lower()
    local = email.split("@", 1)[0].lower()
    generic = local in ROLE_LOCAL_PARTS or (bool(role) and role not in {"person", "personal", "individual"})
    return role or ("role" if generic else "personal"), generic


def _mx_exists(domain: str, *, timeout_seconds: int = 8) -> bool | None:
    try:
        completed = subprocess.run(
            ["dig", "+short", "+time=3", "+tries=1", "MX", domain],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def verify_public_email(email: Any, provider_validation: Any = "", provider_role: Any = "") -> dict[str, Any]:
    normalized = _clean(email).lower()
    role, generic = _email_role(normalized, provider_role) if "@" in normalized else ("", False)
    if not PUBLIC_EMAIL_RE.fullmatch(normalized):
        return {"accepted": False, "status": "invalid_syntax", "mx_valid": None, "role": role, "generic": generic}
    provider = _clean(provider_validation).lower().replace("-", "_").replace(" ", "_")
    if provider in INVALID_PROVIDER_STATES:
        return {"accepted": False, "status": provider, "mx_valid": None, "role": role, "generic": generic}
    mx_valid = _mx_exists(normalized.rsplit("@", 1)[1])
    if provider in VALID_PROVIDER_STATES:
        return {"accepted": True, "status": provider, "mx_valid": mx_valid, "role": role, "generic": generic}
    if mx_valid is True:
        return {"accepted": True, "status": "mx_valid", "mx_valid": True, "role": role, "generic": generic}
    return {
        "accepted": False,
        "status": "mx_missing" if mx_valid is False else "verification_unavailable",
        "mx_valid": mx_valid,
        "role": role,
        "generic": generic,
    }


class ManualNicheEmailError(ValueError):
    pass


def save_manual_niche_email(
    conn,
    *,
    niche_slug: str,
    channel_query: str,
    email: str,
    note: str = "",
) -> dict[str, Any]:
    """Save an admin-found public email and immediately recompute READY."""
    require_cohort_schema(conn)
    verification = verify_public_email(email)
    if not verification["accepted"]:
        raise ManualNicheEmailError(
            f"Email verification failed: {verification['status'].replace('_', ' ')}."
        )
    query = _clean(channel_query)
    if not query:
        raise ManualNicheEmailError("Channel URL or name is required.")
    _niche, pool = ranked_niche_pool(conn, niche_slug)
    normalized = query.casefold().rstrip("/")
    channel_match = re.search(r"/channel/([^/?#]+)", query, re.I)
    direct_id = channel_match.group(1) if channel_match else (query if query.startswith("UC") else "")
    exact = [
        row for row in pool
        if (direct_id and _clean(row.get("youtube_channel_id")) == direct_id)
        or _clean(row.get("title")).casefold() == normalized
        or _clean(row.get("channel_url")).casefold().rstrip("/") == normalized
    ]
    if not exact:
        exact = [row for row in pool if normalized in _clean(row.get("title")).casefold()]
    if not exact:
        raise ManualNicheEmailError("No channel in this niche matched that URL or name.")
    if len(exact) > 1:
        raise ManualNicheEmailError("More than one channel matched; paste the full channel URL.")
    channel = exact[0]
    channel_id = _clean(channel.get("youtube_channel_id"))
    cohort = conn.execute(
        f"""
        SELECT autopilot_lead_id, channel_name
        FROM {COHORT_TABLE}
        WHERE niche_slug=? AND youtube_channel_id=?
        LIMIT 1
        """,
        [niche_slug, channel_id],
    ).fetchone()
    if not cohort:
        raise ManualNicheEmailError("That channel has not been imported into the outreach cohort.")
    lead_id = _clean(cohort[0])
    evidence_url = _clean(channel.get("channel_url")) or f"https://www.youtube.com/channel/{channel_id}"
    if not _is_public_evidence_page(evidence_url):
        evidence_url = f"https://www.youtube.com/channel/{channel_id}"
    normalized_email = _clean(email).lower()
    conn.execute(
        """
        UPDATE autopilot_leads
        SET creator_email=?, email_source='manual_admin',
            email_enrichment_error=NULL, email_enrichment_attempted_at=CURRENT_TIMESTAMP
        WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)
        """,
        [normalized_email, lead_id],
    )
    conn.execute(
        f"""
        UPDATE {COHORT_TABLE}
        SET email_source_type='manual_admin', email_source_url=?, email_note=?,
            email_verification=?, email_validation_scope='mx', email_role=?,
            is_generic_email=?, mx_valid=?, enrichment_status='verified',
            enrichment_attempted_at=CURRENT_TIMESTAMP,
            email_found_at=COALESCE(email_found_at,CURRENT_TIMESTAMP),
            updated_at=CURRENT_TIMESTAMP
        WHERE niche_slug=? AND youtube_channel_id=?
        """,
        [
            evidence_url, _clean(note)[:1000], verification["status"], verification["role"],
            bool(verification["generic"]), verification["mx_valid"], niche_slug, channel_id,
        ],
    )
    counts = refresh_exclusions_and_ready(conn, niche_slug)
    ready_row = conn.execute(
        f"SELECT ready, exclusion_reasons FROM {COHORT_TABLE} WHERE niche_slug=? AND youtube_channel_id=?",
        [niche_slug, channel_id],
    ).fetchone()
    return {
        "channel_name": _clean(cohort[1]) or _clean(channel.get("title")),
        "ready": bool(ready_row and ready_row[0]),
        "exclusion_reasons": _json_list(ready_row[1]) if ready_row else [],
        "counts": counts,
    }


def import_niche_pool(conn, niche_slug: str = DEFAULT_NICHE_SLUG, source: str = DEFAULT_SOURCE) -> dict[str, int]:
    require_cohort_schema(conn)
    niche, pool = ranked_niche_pool(conn, niche_slug)
    discovery = _discovery_by_channel(conn, [_clean(row.get("youtube_channel_id")) for row in pool])
    counts = Counter(pool=len(pool))
    for row in pool:
        channel_id = _clean(row.get("youtube_channel_id"))
        if not channel_id:
            continue
        existing = conn.execute(
            "SELECT CAST(id AS VARCHAR) FROM autopilot_leads WHERE youtube_channel_id = ? LIMIT 1",
            [channel_id],
        ).fetchone()
        created = False
        if existing:
            lead_id = _clean(existing[0])
            counts["existing_leads"] += 1
        else:
            lead_id = str(uuid4())
            drow = discovery.get(channel_id) or {}
            creator_name = _clean(drow.get("creator_name")) or _clean(row.get("title")) or "YouTube Channel"
            conn.execute(
                """
                INSERT INTO autopilot_leads (
                    id, creator_email, creator_name, recipient_name, subscriber_count,
                    youtube_channel_id, channel_id, first_video_id, user_id, brand_id,
                    created_at, converted_at, pipeline_state
                )
                VALUES (?, NULL, ?, NULL, ?, ?, NULL, NULL, NULL, NULL, CURRENT_TIMESTAMP, NULL, 'new')
                """,
                [lead_id, creator_name, row.get("subscriber_count"), channel_id],
            )
            created = True
            counts["new_leads"] += 1
        conn.execute(
            f"""
            INSERT INTO {COHORT_TABLE} (
                niche_slug, youtube_channel_id, autopilot_lead_id, source, snapshot_date,
                niche_rank, subscriber_count, channel_name, created_new_lead,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (niche_slug, youtube_channel_id) DO UPDATE SET
                autopilot_lead_id = EXCLUDED.autopilot_lead_id,
                source = EXCLUDED.source,
                snapshot_date = EXCLUDED.snapshot_date,
                niche_rank = EXCLUDED.niche_rank,
                subscriber_count = EXCLUDED.subscriber_count,
                channel_name = EXCLUDED.channel_name,
                created_new_lead = {COHORT_TABLE}.created_new_lead OR EXCLUDED.created_new_lead,
                updated_at = CURRENT_TIMESTAMP
            """,
            [
                niche_slug, channel_id, lead_id, source, niche.get("snapshot_date"),
                row.get("niche_rank"), row.get("subscriber_count"), row.get("title"), created,
            ],
        )
        counts["tagged"] += 1
    return dict(counts)


def _quality_score(*, icp_fit: bool | None, longform_60d: int, last_upload_at: Any, generic_email: bool) -> int:
    score = 35  # reviewed health niche + English final-pool membership
    if icp_fit is True:
        score += 35
    if longform_60d > 0:
        score += 20
    if last_upload_at:
        score += 10
    if generic_email:
        score -= 5
    return max(0, min(100, score))


def _should_seed_discovery_quality(icp_fit: Any, quality_checked_at: Any) -> bool:
    """Seed legacy discovery evidence only before the cohort's current gate runs."""
    return icp_fit is not None and quality_checked_at is None


def _should_sync_discovery_email(enrichment_status: Any) -> bool:
    """Never replace public evidence already verified by the cohort run."""
    return _clean(enrichment_status) != "verified"


def _failed_enrichment_result(
    *, email: str, evidence_url: str, verification_status: str, error_detail: str
) -> tuple[str, str]:
    if email and not evidence_url:
        return "missing_public_evidence", "missing_public_evidence"
    if email and verification_status:
        return "verification_failed", verification_status
    if error_detail:
        return "enrichment_error", error_detail
    return "no_email_found", "no_email_found"


def sync_existing_discovery_evidence(conn, niche_slug: str = DEFAULT_NICHE_SLUG) -> dict[str, int]:
    """Reuse already collected public evidence without overwriting existing lead data."""
    require_cohort_schema(conn)
    rows = conn.execute(
        f"""
        SELECT c.youtube_channel_id, c.autopilot_lead_id,
               COALESCE(NULLIF(al.creator_email, ''), NULLIF(dl.creator_email, '')) AS candidate_email,
               dl.email_source, dl.email_source_url, dl.email_validation,
               dl.email_validation_scope, dl.email_role, dl.is_generic_email,
               dl.icp_fit, dl.icp_reason, dl.longform_last_60d, dl.last_upload_at,
               COALESCE(NULLIF(dl.channel_url, ''), 'https://www.youtube.com/channel/' || c.youtube_channel_id),
               dl.best_source_video_id, c.quality_checked_at, c.enrichment_status
        FROM {COHORT_TABLE} c
        JOIN autopilot_leads al ON CAST(al.id AS VARCHAR) = CAST(c.autopilot_lead_id AS VARCHAR)
        LEFT JOIN discovery_leads dl ON dl.youtube_channel_id = c.youtube_channel_id
        WHERE c.niche_slug = ?
        ORDER BY c.niche_rank ASC
        """,
        [niche_slug],
    ).fetchall()
    counts = Counter()
    for row in rows:
        channel_id, lead_id = _clean(row[0]), _clean(row[1])
        email = _clean(row[2]).lower()
        source_type = _clean(row[3])
        evidence_url = _public_evidence_url(row[4], source_type, _clean(row[13]), row[14])
        verification = verify_public_email(email, row[5], row[7]) if email else None
        should_sync_email = _should_sync_discovery_email(row[16])
        if email and evidence_url and verification and verification["accepted"] and should_sync_email:
            conn.execute(
                """
                UPDATE autopilot_leads
                SET creator_email = COALESCE(NULLIF(creator_email, ''), ?)
                WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
                """,
                [email, lead_id],
            )
            conn.execute(
                f"""
                UPDATE {COHORT_TABLE}
                SET email_source_type = ?, email_source_url = ?, email_verification = ?,
                    email_validation_scope = ?, email_role = ?, is_generic_email = ?,
                    mx_valid = ?, enrichment_status = 'verified',
                    email_found_at = COALESCE(email_found_at, CURRENT_TIMESTAMP),
                    updated_at = CURRENT_TIMESTAMP
                WHERE niche_slug = ? AND youtube_channel_id = ?
                """,
                [
                    source_type or "existing_public_source", evidence_url, verification["status"],
                    _clean(row[6]), verification["role"], bool(verification["generic"]),
                    verification["mx_valid"], niche_slug, channel_id,
                ],
            )
            counts["verified_existing"] += 1
        elif email and should_sync_email:
            conn.execute(
                f"""
                UPDATE {COHORT_TABLE}
                SET email_source_type = NULLIF(?, ''), email_source_url = NULLIF(?, ''),
                    email_verification = ?, email_role = NULLIF(?, ''),
                    is_generic_email = ?, mx_valid = ?, enrichment_status = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE niche_slug = ? AND youtube_channel_id = ?
                """,
                [
                    source_type, evidence_url, (verification or {}).get("status") or "missing_public_evidence",
                    (verification or {}).get("role") or "", bool((verification or {}).get("generic")),
                    (verification or {}).get("mx_valid"),
                    "missing_public_evidence" if not evidence_url else "verification_failed",
                    niche_slug, channel_id,
                ],
            )
            counts["unverified_existing"] += 1
        if _should_seed_discovery_quality(row[9], row[15]):
            longform_60d = int(row[11] or 0)
            score = _quality_score(
                icp_fit=bool(row[9]), longform_60d=longform_60d,
                last_upload_at=row[12], generic_email=bool(row[8]),
            )
            fit = bool(row[9]) and longform_60d > 0 and row[12] is not None
            reason = _clean(row[10])
            if bool(row[9]) and not fit:
                reason = (reason + " Failed current activity/long-form requirement.").strip()
            conn.execute(
                f"""
                UPDATE {COHORT_TABLE}
                SET quality_fit = ?, quality_score = ?, quality_reason = ?,
                    quality_gate_source = 'discovery_existing', longform_last_60d = ?,
                    last_upload_at = ?, quality_checked_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE niche_slug = ? AND youtube_channel_id = ?
                """,
                [fit, score, reason[:500], longform_60d, row[12], niche_slug, channel_id],
            )
            counts["quality_reused"] += 1
    return dict(counts)


def enrich_missing_public_emails(
    conn,
    *,
    niche_slug: str = DEFAULT_NICHE_SLUG,
    batch_size: int = 20,
    timeout_seconds: int = 240,
) -> dict[str, int | float]:
    """Run the existing public contact enrichment without provisioning or sending."""
    require_cohort_schema(conn)
    rows = conn.execute(
        f"""
        SELECT c.youtube_channel_id, c.autopilot_lead_id
        FROM {COHORT_TABLE} c
        JOIN autopilot_leads al ON CAST(al.id AS VARCHAR) = CAST(c.autopilot_lead_id AS VARCHAR)
        WHERE c.niche_slug = ?
          AND COALESCE(c.enrichment_status, '') NOT IN ('verified', 'no_email_found')
          AND NOT EXISTS (
              SELECT 1
              FROM jsonb_array_elements_text(COALESCE(c.exclusion_reasons, '[]'::jsonb)) exclusion(reason)
              WHERE exclusion.reason IN (
                  'paying_customer','signed_up','internal_test','declined_dnc','unsubscribed',
                  'active_followup','already_emailed','out_of_scope_size','needs_review'
              )
          )
        ORDER BY c.niche_rank ASC, c.subscriber_count DESC NULLS LAST
        """,
        [niche_slug],
    ).fetchall()
    # Do not leave a PostgreSQL transaction idle while the external enrichment
    # actor runs (production enforces idle_in_transaction_session_timeout).
    conn.commit()
    counts: Counter[str] = Counter(selected=len(rows))
    for start in range(0, len(rows), max(1, min(20, int(batch_size)))):
        chunk = rows[start : start + max(1, min(20, int(batch_size)))]
        urls = [f"https://www.youtube.com/channel/{_clean(row[0])}" for row in chunk]
        response = apify_trakk_enrich(urls, timeout_seconds=timeout_seconds, prefer_sync=False)
        results = response.get("results") or []
        errors = response.get("errors") or []
        by_key = {}
        for result in results:
            if not isinstance(result, dict):
                continue
            for key in (_clean(result.get("channel_id")), _clean(result.get("channel_url")).rstrip("/")):
                if key:
                    by_key[key] = result
        fallback_error = "; ".join(_clean(item.get("message") or item.get("error")) for item in errors if isinstance(item, dict))[:500]
        for channel_id_raw, lead_id_raw in chunk:
            channel_id, lead_id = _clean(channel_id_raw), _clean(lead_id_raw)
            channel_url = f"https://www.youtube.com/channel/{channel_id}"
            result = by_key.get(channel_id) or by_key.get(channel_url) or {}
            email = _clean(result.get("email")).lower()
            source_type = _clean(result.get("email_source_type"))
            evidence_url = _public_evidence_url(result.get("email_source_url"), source_type, channel_url)
            verification = verify_public_email(email, result.get("email_validation"), result.get("email_role")) if email else None
            if email and evidence_url and verification and verification["accepted"]:
                conn.execute(
                    """
                    UPDATE autopilot_leads
                    SET creator_email = ?, creator_website = COALESCE(NULLIF(creator_website, ''), ?),
                        email_confidence = ?, email_source = 'trakk',
                        email_enrichment_error = NULL, email_enrichment_attempted_at = CURRENT_TIMESTAMP
                    WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
                      AND COALESCE(creator_email, '') = ''
                    """,
                    [email, _clean(result.get("website")) or None, result.get("email_confidence"), lead_id],
                )
                conn.execute(
                    f"""
                    UPDATE {COHORT_TABLE}
                    SET email_source_type = ?, email_source_url = ?, email_verification = ?,
                        email_validation_scope = ?, email_role = ?, is_generic_email = ?,
                        mx_valid = ?, enrichment_status = 'verified',
                        enrichment_attempted_at = CURRENT_TIMESTAMP,
                        email_found_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                    WHERE niche_slug = ? AND youtube_channel_id = ?
                    """,
                    [
                        source_type or "public_web", evidence_url, verification["status"],
                        _clean(result.get("email_validation_scope")), verification["role"],
                        bool(verification["generic"]), verification["mx_valid"], niche_slug, channel_id,
                    ],
                )
                counts["verified"] += 1
            else:
                status, detail = _failed_enrichment_result(
                    email=email,
                    evidence_url=evidence_url,
                    verification_status=_clean((verification or {}).get("status")),
                    error_detail=_clean(result.get("error")) or fallback_error,
                )
                conn.execute(
                    """
                    UPDATE autopilot_leads
                    SET email_enrichment_error = ?, email_enrichment_attempted_at = CURRENT_TIMESTAMP
                    WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
                    """,
                    [detail[:500], lead_id],
                )
                conn.execute(
                    f"""
                    UPDATE {COHORT_TABLE}
                    SET enrichment_status = ?, email_verification = NULLIF(?, ''),
                        enrichment_attempted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
                    WHERE niche_slug = ? AND youtube_channel_id = ?
                    """,
                    [status, _clean((verification or {}).get("status")), niche_slug, channel_id],
                )
                counts[status] += 1
        conn.commit()
    counts["cost_estimate_mills"] = int(len(rows) * 5)
    return dict(counts)


def _lead_ever_emailed(conn, lead_id: str) -> bool:
    return bool(conn.execute(
        """
        SELECT 1
        FROM short_share_links sl
        LEFT JOIN outreach_scheduled_emails ose ON ose.share_link_id=sl.id
        WHERE CAST(sl.autopilot_lead_id AS VARCHAR)=CAST(? AS VARCHAR)
          AND (
              sl.emailed_at IS NOT NULL
              OR COALESCE(sl.first_email_provider_message_id,'')<>''
              OR sl.followup_sent_at IS NOT NULL
              OR COALESCE(sl.followup_provider_message_id,'')<>''
              OR lower(COALESCE(ose.status,''))='sent'
              OR ose.sent_at IS NOT NULL
              OR COALESCE(ose.provider_message_id,'')<>''
          )
        LIMIT 1
        """,
        [lead_id],
    ).fetchone())


def _lead_has_active_followup(conn, lead_id: str) -> bool:
    return bool(conn.execute(
        """
        SELECT 1
        FROM short_share_links sl
        JOIN outreach_scheduled_emails ose ON ose.share_link_id=sl.id
        WHERE CAST(sl.autopilot_lead_id AS VARCHAR)=CAST(? AS VARCHAR)
          AND lower(COALESCE(ose.status,'')) IN ('scheduled','processing')
          AND COALESCE(ose.sequence_number, CASE WHEN lower(ose.stage)='first' THEN 1 ELSE 2 END) >= 2
        LIMIT 1
        """,
        [lead_id],
    ).fetchone())


def refresh_exclusions_and_ready(conn, niche_slug: str = DEFAULT_NICHE_SLUG) -> dict[str, int]:
    require_cohort_schema(conn)
    rows = conn.execute(
        f"""
        SELECT c.youtube_channel_id, c.autopilot_lead_id, al.creator_email, al.creator_name,
               al.user_id, al.brand_id, al.converted_at, c.email_verification,
               c.quality_fit, c.subscriber_count, c.email_source_type, c.email_source_url,
               c.enrichment_status
        FROM {COHORT_TABLE} c
        JOIN autopilot_leads al ON CAST(al.id AS VARCHAR) = CAST(c.autopilot_lead_id AS VARCHAR)
        WHERE c.niche_slug = ?
        """,
        [niche_slug],
    ).fetchall()
    counts: Counter[str] = Counter()
    for row in rows:
        channel_id, lead_id, email = _clean(row[0]), _clean(row[1]), _clean(row[2]).lower()
        reasons: list[str] = []
        if _is_out_of_scope_size(row[9]):
            reasons.append("out_of_scope_size")
        if _lead_ever_emailed(conn, lead_id):
            reasons.append("already_emailed")
        if _clean(row[10]).lower() == "trakk" and not _is_public_evidence_page(row[11]):
            reasons.append("needs_review")
        user = None
        if _clean(row[4]):
            user = conn.execute(
                """
                SELECT id, password_hash, google_sub, last_login_at, service_mode,
                       subscription_status, stripe_subscription_id, role
                FROM shorts_users WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR) LIMIT 1
                """,
                [_clean(row[4])],
            ).fetchone()
        if user is None and email:
            user = conn.execute(
                """
                SELECT id, password_hash, google_sub, last_login_at, service_mode,
                       subscription_status, stripe_subscription_id, role
                FROM shorts_users
                WHERE lower(COALESCE(email,''))=? OR lower(COALESCE(username,''))=?
                ORDER BY created_at ASC NULLS LAST LIMIT 1
                """,
                [email, email],
            ).fetchone()
        signed_up = bool(
            user
            and (
                _clean(user[1]) or _clean(user[2]) or user[3] is not None
                or conn.execute(
                    "SELECT 1 FROM user_events WHERE CAST(user_id AS VARCHAR)=CAST(? AS VARCHAR) AND event_name='signup' LIMIT 1",
                    [_clean(user[0])],
                ).fetchone()
            )
        )
        paying = bool(user and _clean(user[5]).lower() == "active" and _clean(user[6]))
        if paying:
            reasons.append("paying_customer")
        if signed_up:
            reasons.append("signed_up")
        if user and _clean(user[7]).lower() == "admin":
            reasons.append("internal_test")

        # Reuse the production report's exact internal/test filter.
        test_row = conn.execute(
            f"""
            SELECT 1 FROM autopilot_leads l
            WHERE CAST(l.id AS VARCHAR)=CAST(? AS VARCHAR)
              AND NOT ({outreach_account_filter_sql('l', email_column='creator_email', name_column='creator_name')})
            LIMIT 1
            """,
            [lead_id],
        ).fetchone()
        if test_row and "internal_test" not in reasons:
            reasons.append("internal_test")
        if email and is_recipient_declined(conn, email):
            reasons.append("declined_dnc")
        if email:
            unsubscribed = conn.execute(
                """
                SELECT 1 FROM email_subscriptions
                WHERE lower(email_normalized)=? AND (status='unsubscribed' OR COALESCE(global_unsubscribed,FALSE))
                LIMIT 1
                """,
                [email],
            ).fetchone()
            if unsubscribed:
                reasons.append("unsubscribed")
        if _lead_has_active_followup(conn, lead_id):
            reasons.append("active_followup")
        reasons = list(dict.fromkeys(reasons))
        ready = _is_ready(reasons, row[12], row[7], row[8])
        conn.execute(
            f"""
            UPDATE {COHORT_TABLE}
            SET exclusion_reasons={_json_sql(conn)}, ready=?,
                ready_at=CASE WHEN ? THEN COALESCE(ready_at,CURRENT_TIMESTAMP) ELSE NULL END,
                updated_at=CURRENT_TIMESTAMP
            WHERE niche_slug=? AND youtube_channel_id=?
            """,
            [json.dumps(reasons), ready, ready, niche_slug, channel_id],
        )
        counts["ready" if ready else "not_ready"] += 1
        for reason in reasons:
            counts[f"excluded:{reason}"] += 1
    return dict(counts)


def apply_quality_evidence(
    conn,
    *,
    niche_slug: str,
    evidence: dict[str, dict[str, Any]],
    classify_missing,
) -> dict[str, int]:
    """Refresh activity for all channels and call the existing AI gate only when absent."""
    rows = conn.execute(
        f"""
        SELECT c.youtube_channel_id, c.is_generic_email, dl.icp_fit, dl.icp_reason,
               dl.sweetspot_score, dl.best_source_video_minutes
        FROM {COHORT_TABLE} c
        LEFT JOIN discovery_leads dl ON dl.youtube_channel_id=c.youtube_channel_id
        WHERE c.niche_slug=? ORDER BY c.niche_rank ASC
        """,
        [niche_slug],
    ).fetchall()
    # AI classification is network I/O and can take longer than PostgreSQL's
    # idle-in-transaction timeout. Finish the read transaction before calling it.
    conn.commit()
    decisions: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row[2] is not None:
            continue
        channel_id = _clean(row[0])
        item = evidence.get(channel_id) or {}
        decisions[channel_id] = classify_missing(
            {
                **item,
                "sweetspot_score": row[4],
                "best_source_video_minutes": row[5],
            }
        )
    counts: Counter[str] = Counter()
    for row in rows:
        channel_id = _clean(row[0])
        item = evidence.get(channel_id) or {}
        longform_60d = int(item.get("longform_last_60d") or 0)
        last_upload_at = item.get("last_upload_at")
        icp_fit = row[2]
        reason = _clean(row[3])
        gate_source = "discovery_existing"
        if icp_fit is None:
            decision = decisions.get(channel_id) or {}
            icp_fit = decision.get("icp_fit")
            reason = _clean(decision.get("icp_reason"))
            gate_source = "discovery_ai_current"
            counts["ai_gate_run"] += 1
        else:
            counts["ai_gate_reused"] += 1
        active = bool(last_upload_at)
        fit = icp_fit is True and active and longform_60d > 0
        if icp_fit is True and not fit:
            reason = (reason + " Failed current 60-day activity/long-form requirement.").strip()
        score = _quality_score(
            icp_fit=True if icp_fit is True else False if icp_fit is False else None,
            longform_60d=longform_60d,
            last_upload_at=last_upload_at,
            generic_email=bool(row[1]),
        )
        conn.execute(
            f"""
            UPDATE {COHORT_TABLE}
            SET quality_fit=?, quality_score=?, quality_reason=?, quality_gate_source=?,
                longform_last_60d=?, last_upload_at=?, quality_checked_at=CURRENT_TIMESTAMP,
                updated_at=CURRENT_TIMESTAMP
            WHERE niche_slug=? AND youtube_channel_id=?
            """,
            [fit, score, reason[:500], gate_source, longform_60d, last_upload_at, niche_slug, channel_id],
        )
        counts["passed"] += int(fit)
        counts["failed"] += int(not fit)
    return dict(counts)


def load_niche_outreach_progress(conn, niche_slug: str) -> dict[str, Any] | None:
    if not table_columns(conn, COHORT_TABLE):
        return None
    require_cohort_schema(conn)
    summary = conn.execute(
        f"""
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE quality_fit IS TRUE),
               COUNT(*) FILTER (WHERE enrichment_status='verified'),
               COUNT(*) FILTER (WHERE ready IS TRUE),
               COUNT(*) FILTER (WHERE subscriber_count>?),
               COUNT(*) FILTER (WHERE enrichment_status<>'verified' OR enrichment_status IS NULL)
        FROM {COHORT_TABLE} WHERE niche_slug=?
        """,
        [OUTREACH_MAX_SUBS, niche_slug],
    ).fetchone()
    if not summary or not int(summary[0] or 0):
        return None
    ready_rows = conn.execute(
        f"""
        SELECT channel_name, subscriber_count, niche_rank, email_source_type
        FROM {COHORT_TABLE}
        WHERE niche_slug=? AND ready IS TRUE
        ORDER BY niche_rank ASC
        """,
        [niche_slug],
    ).fetchall()
    lookup_rows = conn.execute(
        f"""
        SELECT channel_name, subscriber_count, niche_rank, youtube_channel_id
        FROM {COHORT_TABLE}
        WHERE niche_slug=? AND quality_fit IS TRUE
          AND COALESCE(subscriber_count,0) BETWEEN 1000 AND ?
          AND COALESCE(enrichment_status,'')<>'verified'
          AND jsonb_array_length(COALESCE(exclusion_reasons,'[]'::jsonb))=0
        ORDER BY niche_rank ASC
        """,
        [niche_slug, OUTREACH_MAX_SUBS],
    ).fetchall()
    return {
        "total": int(summary[0] or 0),
        "quality_passed": int(summary[1] or 0),
        "verified": int(summary[2] or 0),
        "ready": int(summary[3] or 0),
        "out_of_scope_size": int(summary[4] or 0),
        "without_verified_email": int(summary[5] or 0),
        "ready_rows": [
            {
                "channel_name": _clean(row[0]), "subscriber_count": int(row[1] or 0),
                "niche_rank": int(row[2] or 0), "source_type": _clean(row[3]),
            }
            for row in ready_rows
        ],
        "lookup_rows": [
            {
                "channel_name": _clean(row[0]), "subscriber_count": int(row[1] or 0),
                "niche_rank": int(row[2] or 0), "youtube_channel_id": _clean(row[3]),
            }
            for row in lookup_rows
        ],
    }


def build_phase_a_report(conn, *, niche_slug: str, daily_new_cap: int) -> str:
    require_cohort_schema(conn)
    summary = conn.execute(
        f"""
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE created_new_lead),
               COUNT(*) FILTER (WHERE enrichment_status='verified'),
               COUNT(*) FILTER (WHERE email_verification IN ('valid','verified','deliverable','safe','accept_all','mx_valid')),
               COUNT(*) FILTER (WHERE quality_fit IS TRUE),
               COUNT(*) FILTER (WHERE ready IS TRUE),
               COUNT(*) FILTER (WHERE enrichment_status='no_email_found')
        FROM {COHORT_TABLE} WHERE niche_slug=?
        """,
        [niche_slug],
    ).fetchone()
    total, new_leads, emails_found, verified, passed, ready, no_email = [int(value or 0) for value in summary]
    exclusion_rows = conn.execute(
        f"""
        SELECT reason, COUNT(*)
        FROM {COHORT_TABLE} c
        CROSS JOIN LATERAL jsonb_array_elements_text(COALESCE(c.exclusion_reasons,'[]'::jsonb)) reason
        WHERE c.niche_slug=? GROUP BY reason ORDER BY COUNT(*) DESC, reason
        """,
        [niche_slug],
    ).fetchall()
    ready_rows = conn.execute(
        f"""
        SELECT channel_name, subscriber_count, niche_rank,
               COALESCE(NULLIF(email_source_type,''),'public source'), quality_score
        FROM {COHORT_TABLE}
        WHERE niche_slug=? AND ready IS TRUE
        ORDER BY niche_rank ASC, subscriber_count DESC NULLS LAST
        """,
        [niche_slug],
    ).fetchall()
    no_email_rows = conn.execute(
        f"""
        SELECT channel_name, subscriber_count, niche_rank
        FROM {COHORT_TABLE}
        WHERE niche_slug=? AND quality_fit IS TRUE
          AND COALESCE(subscriber_count,0) BETWEEN 1000 AND ?
          AND COALESCE(enrichment_status,'')<>'verified'
          AND jsonb_array_length(COALESCE(exclusion_reasons,'[]'::jsonb))=0
        ORDER BY niche_rank ASC
        """,
        [niche_slug, OUTREACH_MAX_SUBS],
    ).fetchall()
    pending = int(conn.execute(
        f"""
        SELECT COUNT(*) FROM {COHORT_TABLE} c
        JOIN autopilot_leads al ON CAST(al.id AS VARCHAR)=CAST(c.autopilot_lead_id AS VARCHAR)
        WHERE c.niche_slug=? AND COALESCE(al.creator_email,'')=''
          AND COALESCE(c.enrichment_status,'') NOT IN ('no_email_found','missing_public_evidence','verification_failed')
        """,
        [niche_slug],
    ).fetchone()[0] or 0)
    days = math.ceil(ready / max(1, int(daily_new_cap)))
    exclusion_text = ", ".join(f"{row[0]}={int(row[1])}" for row in exclusion_rows) or "none"
    lines = [
        "# Women's Hormones & Midlife Health — Phase A Lead Report",
        "",
        f"Generated **{datetime.now(timezone.utc).astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()} PT**. No email addresses are included. No emails were sent.",
        "",
        "## Funnel",
        "",
        "| Stage | Count |",
        "|---|---:|",
        f"| Your Niche pool | {total} |",
        f"| New `autopilot_leads` created | {new_leads} |",
        f"| Public-source emails found | {emails_found} |",
        f"| Emails verified | {verified} |",
        f"| Passed quality gate | {passed} |",
        f"| READY to email | {ready} |",
        f"| No public email found | {no_email} |",
        f"| Enrichment still pending | {pending} |",
        "",
        f"Exclusions (overlapping tags): **{exclusion_text}**.",
        "",
        "## READY leads",
        "",
        "| Channel | Subscribers | Niche rank | Email source type | Quality score |",
        "|---|---:|---:|---|---:|",
    ]
    lines.extend(
        f"| {_md(row[0])} | {int(row[1] or 0):,} | {int(row[2] or 0)} | {_md(row[3])} | {int(row[4] or 0)} |"
        for row in ready_rows
    )
    if not ready_rows:
        lines.append("| None | — | — | — | — |")
    lines.extend([
        "",
        "## In-scope manual lookup queue",
        "",
        f"Count: **{len(no_email_rows)}**. These channels are at most {OUTREACH_MAX_SUBS:,} subscribers, passed quality, have no exclusion tag, and still lack a verified public email:",
        "",
        "| Channel | Subscribers | Niche rank |",
        "|---|---:|---:|",
    ])
    lines.extend(
        f"| {_md(row[0])} | {int(row[1] or 0):,} | {int(row[2] or 0)} |"
        for row in no_email_rows
    )
    if not no_email_rows:
        lines.append("| None | — | — |")
    lines.extend([
        "",
        "## Sending estimate",
        "",
        f"At the current new-email cap of **{daily_new_cap}/day**, all **{ready} READY** leads require approximately **{days} day(s)**. This is an estimate only; Phase B is not enabled.",
        "",
        "## Notes",
        "",
        "- Existing AI ICP decisions were reused; the same gate was run only for channels without a prior decision.",
        "- Current 60-day activity and long-form suitability are required in addition to the AI decision.",
        "- Role addresses are allowed but flagged. Evidence must be a public URL; guessed addresses are never accepted.",
        "- Exclusions are tags, not deletions. Existing follow-up sequences were left unchanged.",
    ])
    return "\n".join(lines) + "\n"
