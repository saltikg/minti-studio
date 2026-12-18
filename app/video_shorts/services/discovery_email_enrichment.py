from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List

from app.video_shorts.services.apify_enrich import ApifyOutOfCreditError, apify_trakk_enrich
from app.video_shorts.services.db import get_db, table_columns
from app.video_shorts.services.discovery_promote_queue import store_outreach_first_name_if_needed
from app.video_shorts.services.discovery_hunter import run_hunter_for_lead
from app.video_shorts.services.discovery_email_priority import refresh_enrichment_priorities


DEFAULT_CYCLE_TRAKK_CAP = 38
DEFAULT_BATCH_SIZE = DEFAULT_CYCLE_TRAKK_CAP
MAX_BATCH_SIZE = 150
ENRICHMENT_TIMEOUT_SECONDS = 240
DEFAULT_DAILY_TRAKK_CAP = 150
logger = logging.getLogger(__name__)


def _coerce_batch_size(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = DEFAULT_BATCH_SIZE
    return max(1, min(MAX_BATCH_SIZE, parsed))


def configured_auto_batch_size(default: int = DEFAULT_BATCH_SIZE) -> int:
    configured = os.getenv("TRAKK_CYCLE_CAP")
    if configured in (None, ""):
        configured = os.getenv("DISCOVERY_EMAIL_ENRICH_BATCH_SIZE", default)
    return _coerce_batch_size(configured)


def configured_daily_trakk_cap(default: int = DEFAULT_DAILY_TRAKK_CAP) -> int:
    try:
        parsed = int(os.getenv("TRAKK_DAILY_CAP", default))
    except (TypeError, ValueError):
        parsed = default
    return max(0, min(10000, parsed))


def ensure_discovery_email_enrichment_schema(conn) -> None:
    if "email_source_type" not in table_columns(conn, "discovery_leads"):
        conn.execute("ALTER TABLE discovery_leads ADD COLUMN email_source_type VARCHAR")


def _channel_url(channel_id: str, channel_url: str | None = None) -> str:
    url = str(channel_url or "").strip()
    if url:
        return url
    channel_id = str(channel_id or "").strip()
    return f"https://www.youtube.com/channel/{channel_id}" if channel_id else ""


def _utc_day_start() -> datetime:
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def _auto_trakk_remaining(conn) -> tuple[bool, int, int, int]:
    control_columns = table_columns(conn, "discovery_automation_control")
    if not control_columns:
        return False, configured_daily_trakk_cap(), 0, 0
    default_daily_cap = configured_daily_trakk_cap()
    max_trakk_per_day_sql = "max_trakk_per_day" if "max_trakk_per_day" in control_columns else str(default_daily_cap)
    row = conn.execute(
        f"""
        SELECT enabled, {max_trakk_per_day_sql}
        FROM discovery_automation_control
        WHERE id = 1
        LIMIT 1
        """
    ).fetchone()
    enabled = bool(row and row[0])
    persisted_cap = max(0, int(row[1] if row and row[1] is not None else default_daily_cap))
    daily_cap = configured_daily_trakk_cap(persisted_cap)
    lead_columns = table_columns(conn, "discovery_leads")
    if "enrichment_attempted_at" not in lead_columns:
        return enabled, daily_cap, 0, daily_cap
    discovery_used = 0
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
        [_utc_day_start()],
    ).fetchone()
    discovery_used = int((used_row[0] if used_row else 0) or 0)
    autopilot_used = 0
    autopilot_columns = table_columns(conn, "autopilot_leads")
    if "email_enrichment_attempted_at" in autopilot_columns:
        autopilot_row = conn.execute(
            """
            SELECT COUNT(*)
            FROM autopilot_leads
            WHERE email_enrichment_attempted_at >= ?
              AND COALESCE(email_source, '') IN ('', 'trakk')
            """,
            [_utc_day_start()],
        ).fetchone()
        autopilot_used = int((autopilot_row[0] if autopilot_row else 0) or 0)
    used = discovery_used + autopilot_used
    return enabled, daily_cap, used, max(0, daily_cap - used)


def _claim_leads(conn, batch_size: int, *, auto: bool = False, job_id: str = "") -> List[Dict[str, Any]]:
    refresh_enrichment_priorities(conn)
    blocked = conn.execute(
        "SELECT 1 FROM discovery_leads WHERE status = 'email_out_of_credit' LIMIT 1"
    ).fetchone()
    if blocked:
        logger.warning("trakk_auto_enrich_blocked_out_of_credit")
        return []
    if auto:
        enabled, daily_cap, used, remaining = _auto_trakk_remaining(conn)
        if not enabled:
            logger.info("trakk_auto_enrich_disabled")
            return []
        if remaining <= 0:
            logger.info("trakk_daily_cap_reached used=%s cap=%s", used, daily_cap)
            return []
        batch_size = min(batch_size, remaining)
    retry_columns = table_columns(conn, "discovery_leads")
    has_retry_count = "email_enrichment_retry_count" in retry_columns
    retry_count_sql = "COALESCE(email_enrichment_retry_count, 0)" if has_retry_count else "0"
    candidate_sql = f"""
        status = 'icp_qualified'
        OR (
            status = 'email_failed'
            AND {retry_count_sql} < 1
            AND enrichment_attempted_at <= CURRENT_TIMESTAMP - INTERVAL '1 hour'
            AND lower(COALESCE(email_enrichment_error, '')) <> 'no_email_found'
            AND lower(COALESCE(email_enrichment_error, '')) ~ '(timeout|timed out|http 50[0-9]|bad gateway|service unavailable|gateway timeout|connection|status=failed|actor.*failed)'
        )
    """
    has_job_tracking = "email_enrichment_job_id" in table_columns(conn, "discovery_leads")
    job_assignment = ", email_enrichment_job_id = ?" if has_job_tracking else ""
    job_params = [str(job_id or "").strip() or None] if has_job_tracking else []
    if getattr(conn, "backend_name", "") == "postgres":
        rows = conn.execute(
            f"""
            WITH candidates AS (
                SELECT id
                FROM discovery_leads
                WHERE ({candidate_sql})
                  AND COALESCE(email_enrichment_excluded, false) = false
                  AND COALESCE(creator_email, '') = ''
                  AND COALESCE(autopilot_lead_id, '') = ''
                  AND NOT EXISTS (
                      SELECT 1
                      FROM autopilot_leads al
                      WHERE al.youtube_channel_id = discovery_leads.youtube_channel_id
                  )
                ORDER BY COALESCE(email_enrichment_priority, 2) ASC,
                         CASE WHEN icp_fit IS TRUE THEN 0 ELSE 1 END,
                         last_discovered_at DESC NULLS LAST,
                         enrichment_attempted_at ASC NULLS FIRST, id DESC
                LIMIT ?
                FOR UPDATE SKIP LOCKED
            )
            UPDATE discovery_leads AS d
            SET status = 'email_enriching',
                enrichment_attempted_at = CURRENT_TIMESTAMP,
                email_enrichment_error = NULL
                {", email_enrichment_retry_count = CASE WHEN d.status = 'email_failed' THEN COALESCE(d.email_enrichment_retry_count, 0) + 1 ELSE COALESCE(d.email_enrichment_retry_count, 0) END" if has_retry_count else ""}
                {job_assignment}
            FROM candidates
            WHERE d.id = candidates.id
            RETURNING d.id, d.youtube_channel_id, d.channel_url, {retry_count_sql}
            """,
            [batch_size, *job_params],
        ).fetchall()
    else:
        retry_filter = """
            status = 'icp_qualified'
            OR (
                status = 'email_failed'
                AND COALESCE(email_enrichment_retry_count, 0) < 1
                AND enrichment_attempted_at <= CURRENT_TIMESTAMP - INTERVAL '1 hour'
                AND lower(COALESCE(email_enrichment_error, '')) <> 'no_email_found'
                AND (
                    lower(COALESCE(email_enrichment_error, '')) LIKE '%timeout%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%timed out%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%http 50%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%bad gateway%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%service unavailable%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%connection%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%status=failed%'
                    OR lower(COALESCE(email_enrichment_error, '')) LIKE '%actor%failed%'
                )
            )
        """ if has_retry_count else "status = 'icp_qualified'"
        rows = conn.execute(
            f"""
            SELECT id, youtube_channel_id, channel_url, COALESCE(email_enrichment_retry_count, 0), status
            FROM discovery_leads
            WHERE ({retry_filter})
              AND COALESCE(email_enrichment_excluded, false) = false
              AND COALESCE(creator_email, '') = ''
              AND COALESCE(autopilot_lead_id, '') = ''
              AND NOT EXISTS (
                  SELECT 1
                  FROM autopilot_leads al
                  WHERE al.youtube_channel_id = discovery_leads.youtube_channel_id
              )
            ORDER BY COALESCE(email_enrichment_priority, 2) ASC,
                     CASE WHEN icp_fit IS TRUE THEN 0 ELSE 1 END,
                     last_discovered_at DESC,
                     enrichment_attempted_at ASC, id DESC
            LIMIT ?
            """,
            [batch_size],
        ).fetchall()
        ids = [row[0] for row in rows]
        if ids:
            placeholders = ", ".join("?" for _ in ids)
            conn.execute(
                f"""
                UPDATE discovery_leads
                SET status = 'email_enriching',
                    enrichment_attempted_at = CURRENT_TIMESTAMP,
                    email_enrichment_error = NULL
                    {", email_enrichment_retry_count = CASE WHEN status = 'email_failed' THEN COALESCE(email_enrichment_retry_count, 0) + 1 ELSE COALESCE(email_enrichment_retry_count, 0) END" if has_retry_count else ""}
                    {job_assignment}
                WHERE id IN ({placeholders})
                """,
                [*job_params, *ids],
            )

    return [
        {
            "id": row[0],
            "youtube_channel_id": str(row[1] or ""),
            "channel_url": str(row[2] or ""),
            "retry_count": int(row[3] or 0) + (1 if len(row) > 4 and row[4] == "email_failed" else 0),
        }
        for row in rows
    ]


def _result_key(result: Dict[str, Any]) -> str:
    return str(result.get("channel_id") or result.get("channel_url") or "").strip().rstrip("/")


def _short_error(value: Any) -> str:
    text = str(value or "").strip()
    return text[:500] if text else "no_email_found"


def _should_fallback_to_hunter(failure: str, retry_count: int) -> bool:
    return failure == "no_email_found" or int(retry_count or 0) >= 1


def _mark_failed(conn, lead_id: Any, error: str) -> None:
    clear_job = ", email_enrichment_job_id = NULL" if "email_enrichment_job_id" in table_columns(conn, "discovery_leads") else ""
    conn.execute(
        f"""
        UPDATE discovery_leads
        SET status = 'email_failed',
            email_enrichment_error = ?
            {clear_job}
        WHERE id = ?
        """,
        [_short_error(error), lead_id],
    )


def _mark_enriched(conn, lead_id: Any, result: Dict[str, Any]) -> None:
    clear_job = ", email_enrichment_job_id = NULL" if "email_enrichment_job_id" in table_columns(conn, "discovery_leads") else ""
    source_type_assignment = "email_source_type = NULLIF(?, '')," if "email_source_type" in table_columns(conn, "discovery_leads") else ""
    conn.execute(
        f"""
        UPDATE discovery_leads
        SET creator_email = CASE
                WHEN COALESCE(creator_email, '') = '' THEN NULLIF(?, '')
                ELSE creator_email
            END,
            email_confidence = ?,
            email_validation = NULLIF(?, ''),
            email_validation_scope = NULLIF(?, ''),
            email_role = NULLIF(?, ''),
            is_generic_email = ?,
            email_source = 'trakk',
            email_source_url = NULLIF(?, ''),
            {source_type_assignment}
            website = NULLIF(?, ''),
            phone = NULLIF(?, ''),
            lead_tier = NULLIF(?, ''),
            has_hidden_email = ?,
            protected_email_status = NULLIF(?, ''),
            email_enriched_at = CURRENT_TIMESTAMP,
            email_enrichment_error = NULL,
            status = 'email_enriched'
            {clear_job}
        WHERE id = ?
        """,
        [
            str(result.get("email") or "").strip(),
            result.get("email_confidence"),
            str(result.get("email_validation") or "").strip(),
            str(result.get("email_validation_scope") or "").strip(),
            str(result.get("email_role") or "").strip(),
            result.get("is_generic_email"),
            str(result.get("email_source_url") or "").strip(),
            *([str(result.get("email_source_type") or "").strip()] if source_type_assignment else []),
            str(result.get("website") or "").strip(),
            str(result.get("phone") or "").strip(),
            str(result.get("lead_tier") or "").strip(),
            result.get("has_hidden_email"),
            str(result.get("protected_email_status") or "").strip(),
            lead_id,
        ],
    )


def enrich_discovery_email_batch(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    payload = payload or {}
    batch_size = _coerce_batch_size(payload.get("batch_size") or configured_auto_batch_size())
    auto = bool(payload.get("auto"))

    conn = get_db()
    try:
        ensure_discovery_email_enrichment_schema(conn)
        claimed = _claim_leads(conn, batch_size, auto=auto, job_id=str(payload.get("job_id") or ""))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    if not claimed:
        return {"claimed": 0, "enriched": 0, "failed": 0, "cost_estimate": 0.0, "auto": auto}

    urls = [_channel_url(row["youtube_channel_id"], row.get("channel_url")) for row in claimed]
    urls = [url for url in urls if url]
    try:
        response = apify_trakk_enrich(urls, timeout_seconds=ENRICHMENT_TIMEOUT_SECONDS, prefer_sync=False)
    except ApifyOutOfCreditError:
        conn = get_db()
        try:
            for lead in claimed:
                conn.execute(
                    """UPDATE discovery_leads
                       SET status = 'email_out_of_credit', email_enrichment_error = 'apify_out_of_credit',
                           email_enrichment_job_id = NULL
                       WHERE id = ?""",
                    [lead["id"]],
                )
            conn.commit()
        finally:
            conn.close()
        from app.video_shorts.services.discovery_health import send_discovery_alert_once
        send_discovery_alert_once(
            "discovery_health:apify_out_of_credit",
            "apify_out_of_credit",
            {"claimed_leads": len(claimed)},
        )
        return {"claimed": len(claimed), "enriched": 0, "failed": len(claimed), "out_of_credit": True, "auto": auto}
    except Exception as exc:
        logger.warning("trakk_actor_run_failed claimed=%s error=%s", len(claimed), _short_error(exc))
        response = {"results": [], "errors": [{"message": _short_error(exc)}]}
    results = response.get("results") or []
    errors = response.get("errors") or []
    fallback_error = "; ".join(str(error.get("message") or error.get("error") or "") for error in errors if isinstance(error, dict))

    by_key = {_result_key(result): result for result in results if isinstance(result, dict) and _result_key(result)}
    enriched = 0
    failed = 0
    greeting_tasks: List[tuple[Any, Dict[str, Any]]] = []
    hunter_lead_ids: List[Any] = []

    conn = get_db()
    try:
        for lead in claimed:
            try:
                lead_url = _channel_url(lead["youtube_channel_id"], lead.get("channel_url")).rstrip("/")
                result = by_key.get(lead["youtube_channel_id"]) or by_key.get(lead_url) or {}
                if result.get("email"):
                    _mark_enriched(conn, lead["id"], result)
                    greeting_tasks.append((lead["id"], result))
                    enriched += 1
                else:
                    failure = _short_error(result.get("error") or fallback_error or "no_email_found")
                    _mark_failed(conn, lead["id"], failure)
                    if _should_fallback_to_hunter(failure, int(lead.get("retry_count") or 0)):
                        hunter_lead_ids.append(lead["id"])
                    failed += 1
                conn.commit()
            except Exception as exc:
                conn.rollback()
                try:
                    _mark_failed(conn, lead["id"], str(exc))
                    conn.commit()
                except Exception:
                    conn.rollback()
                failed += 1
    finally:
        conn.close()

    for lead_id, result in greeting_tasks:
        try:
            store_outreach_first_name_if_needed(lead_id, result)
        except Exception:
            logger.exception("Could not store outreach first name for discovery lead id=%s", lead_id)

    hunter = {"called": 0, "verified": 0, "unverified": 0, "limit_reached": False}
    for lead_id in hunter_lead_ids:
        try:
            hunter_result = run_hunter_for_lead(lead_id)
            hunter["called"] += int(bool(hunter_result.get("hunter_called")))
            hunter["verified"] += int(hunter_result.get("status") == "found_verified")
            hunter["unverified"] += int(hunter_result.get("status") == "unverified")
            if hunter_result.get("status") == "limit_reached":
                hunter["limit_reached"] = True
                break
        except Exception:
            logger.exception("Hunter fallback failed for discovery lead id=%s", lead_id)

    return {
        "claimed": len(claimed),
        "enriched": enriched,
        "failed": failed,
        "cost_estimate": round(len(claimed) * 0.005, 3),
        "auto": auto,
        "hunter": hunter,
    }


def restore_claimed_discovery_leads(job_id: str) -> int:
    clean_job_id = str(job_id or "").strip()
    if not clean_job_id:
        return 0
    conn = get_db()
    try:
        if "email_enrichment_job_id" not in table_columns(conn, "discovery_leads"):
            return 0
        result = conn.execute(
            """
            UPDATE discovery_leads
            SET status = 'icp_qualified',
                email_enrichment_job_id = NULL,
                email_enrichment_error = NULL
            WHERE status = 'email_enriching'
              AND email_enrichment_job_id = ?
            """,
            [clean_job_id],
        )
        conn.commit()
        return int(getattr(result, "rowcount", 0) or 0)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
