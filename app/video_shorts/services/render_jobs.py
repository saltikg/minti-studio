from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Sequence
from uuid import uuid4

from app.video_shorts.config import (
    MAX_GLOBAL_CONCURRENT_JOBS,
    SECOND_RENDER_MIN_MEM_AVAILABLE_MB,
)
from app.video_shorts.services.db import autopilot_billing_paused_sql, get_db, get_db_readonly, table_columns
from app.video_shorts.services.usage_metering import (
    ensure_usage_metering_schema,
    finalize_export,
    release_export,
)
from app.video_shorts.services.email_verification import send_resend_email


JOBS_TABLE = "shorts_render_jobs"
JOB_TYPE_RENDER_SHORT = "render_short"
JOB_TYPE_GENERATE_COVER = "generate_cover"
JOB_TYPE_PREPARE_COVER_CANDIDATES = "prepare_cover_candidates"
JOB_TYPE_INGEST_YOUTUBE = "ingest_youtube"
JOB_TYPE_NORMALIZE_UPLOAD = "normalize_upload"
JOB_TYPE_PREVIEW_FRAME = "preview_frame"
JOB_TYPE_TRANSCRIBE_UPLOAD = "transcribe_upload"
JOB_TYPE_AUTO_SUGGEST_RENDER = "auto_suggest_render"
JOB_TYPE_ADMIN_PROXY_TRANSCRIPT = "admin_proxy_transcript"
JOB_TYPE_NICHE_CAPTION_ARCHIVE = "niche_caption_archive"
JOB_TYPE_NICHE_SHORT_IDEAS = "niche_short_ideas"
JOB_TYPE_NICHE_BUILD = "niche_build"
JOB_TYPE_NICHE_JUDGE_TEST = "niche_judge_test"
JOB_TYPE_NICHE_AUDIT = "niche_audit"
JOB_TYPE_PUBLISH_SHORT = "publish_short"
JOB_TYPE_INSTAGRAM_COMMENT_WEBHOOK = "instagram_comment_webhook"
JOB_TYPE_ENRICH_DISCOVERY_EMAILS = "enrich_discovery_emails"
JOB_TYPE_ENRICH_AUTOPILOT_DISCOVERY_EMAILS = "enrich_autopilot_discovery_emails"
JOB_TYPE_PURGE_VIDEO = "purge_video"
JOB_TYPE_TRANSCRIPTION_LAB = "transcription_lab"
DISCOVERY_JOB_ORIGIN = "discovery_demo"
ADMIN_JOB_ORIGIN = "admin"
CUSTOMER_JOB_ORIGIN = "customer"
AUTO_RENDER_JOB_ORIGIN = "auto"
GUEST_JOB_ORIGIN = "guest"
AUTO_RENDER_JOB_PRIORITY = -10
GUEST_JOB_PRIORITY = -50
DISCOVERY_JOB_PRIORITY = -100
JOB_STATUS_QUEUED = "queued"
JOB_STATUS_PROCESSING = "processing"
JOB_STATUS_DONE = "done"
JOB_STATUS_FAILED = "failed"
JOB_STATUS_CANCELLED = "cancelled"
JOB_STATUS_DEFERRED = "deferred"
ACTIVE_JOB_STATUSES = (JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, JOB_STATUS_DEFERRED)
DEFAULT_MAX_ATTEMPTS = 3
DISCOVERY_MEDIA_JOB_TYPES = (
    JOB_TYPE_INGEST_YOUTUBE,
    JOB_TYPE_NORMALIZE_UPLOAD,
    JOB_TYPE_TRANSCRIBE_UPLOAD,
    JOB_TYPE_RENDER_SHORT,
    JOB_TYPE_PREVIEW_FRAME,
    JOB_TYPE_PREPARE_COVER_CANDIDATES,
    JOB_TYPE_GENERATE_COVER,
    JOB_TYPE_AUTO_SUGGEST_RENDER,
    JOB_TYPE_ADMIN_PROXY_TRANSCRIPT,
)

_duckdb_claim_lock = threading.Lock()
_blank_origin_warning_lock = threading.Lock()
_blank_origin_warning_at = 0.0
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def _json_column_type(conn) -> str:
    return "JSONB" if getattr(conn, "backend_name", "") == "postgres" else "TEXT"


def _json_value_sql(conn, param_placeholder: str = "?") -> str:
    if getattr(conn, "backend_name", "") == "postgres":
        return f"CAST({param_placeholder} AS JSONB)"
    return param_placeholder


def _serialize_json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _serialize_timing(value: Any) -> Optional[str]:
    try:
        return _serialize_json(value)
    except Exception:
        logger.warning("Render timing serialization failed; continuing without timing payload", exc_info=True)
        return None


def _parse_json(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except Exception:
        return None


def _json_origin_expr(conn) -> str:
    if getattr(conn, "backend_name", "") == "postgres":
        return "payload_json->>'job_origin'"
    return "json_extract_string(payload_json, '$.job_origin')"


def _guest_job_clause(conn, alias: str = "") -> str:
    return f"{_payload_origin_sql(conn, alias)} = '{GUEST_JOB_ORIGIN}'"


def _auto_job_clause(conn, alias: str = "") -> str:
    return f"{_payload_origin_sql(conn, alias)} = '{AUTO_RENDER_JOB_ORIGIN}'"


def _payload_text_sql(conn, key: str, alias: str = "") -> str:
    column = f"{alias}.payload_json" if alias else "payload_json"
    if getattr(conn, "backend_name", "") == "postgres":
        return f"COALESCE({column}->>'{key}', '')"
    return f"COALESCE(json_extract_string({column}, '$.{key}'), '')"


def _customer_initiated_job_clause(conn, alias: str = "candidate") -> str:
    job_type = f"{alias}.type" if alias else "type"
    origin = _payload_origin_sql(conn, alias)
    made_by_admin = f"LOWER({_payload_text_sql(conn, 'made_by_admin', alias)}) IN ('true', '1')"
    made_by_customer = f"LOWER({_payload_text_sql(conn, 'made_by_customer', alias)}) IN ('true', '1')"
    auto_suggest_default = f"LOWER({_payload_text_sql(conn, 'auto_suggest_default', alias)}) IN ('true', '1')"
    ingest_source = f"LOWER({_payload_text_sql(conn, 'ingest_source', alias)})"
    auto_suggest_mode = f"LOWER({_payload_text_sql(conn, 'auto_suggest_mode', alias)})"
    return f"""
        NOT ({made_by_admin})
        AND {origin} NOT IN ('{ADMIN_JOB_ORIGIN}', '{GUEST_JOB_ORIGIN}', '{DISCOVERY_JOB_ORIGIN}')
        AND (
          {job_type} IN ('{JOB_TYPE_INGEST_YOUTUBE}', '{JOB_TYPE_NORMALIZE_UPLOAD}', '{JOB_TYPE_PREVIEW_FRAME}')
          OR (
            {job_type} = '{JOB_TYPE_AUTO_SUGGEST_RENDER}'
            AND (
              {made_by_customer}
              OR {ingest_source} IN ('user_local_upload', 'user_youtube_import')
              OR {auto_suggest_mode} = 'user_added'
            )
          )
          OR (
            {job_type} = '{JOB_TYPE_RENDER_SHORT}'
            AND (
              {origin} = '{CUSTOMER_JOB_ORIGIN}'
              OR {made_by_customer}
              OR {auto_suggest_default}
            )
          )
        )
    """.strip()


def _autopilot_billing_paused_clause(conn, alias: str = "candidate") -> str:
    paused_job_types = ", ".join(
        f"'{value}'"
        for value in (
            JOB_TYPE_INGEST_YOUTUBE,
            JOB_TYPE_NORMALIZE_UPLOAD,
            JOB_TYPE_TRANSCRIBE_UPLOAD,
            JOB_TYPE_AUTO_SUGGEST_RENDER,
            JOB_TYPE_RENDER_SHORT,
            JOB_TYPE_PUBLISH_SHORT,
        )
    )
    return f"""
        {alias}.type IN ({paused_job_types})
        AND {autopilot_billing_paused_sql(conn, f'{alias}.user_id')}
    """.strip()


def _is_guest_user(conn, user_id: Any) -> bool:
    clean_user_id = str(user_id or "").strip()
    if not clean_user_id:
        return False
    try:
        cols = table_columns(conn, "shorts_users")
        if "is_guest" not in cols:
            return False
        row = conn.execute(
            "SELECT COALESCE(is_guest, FALSE) FROM shorts_users WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR) LIMIT 1",
            [clean_user_id],
        ).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _is_autopilot_user(conn, user_id: Any) -> bool:
    clean_user_id = str(user_id or "").strip()
    if not clean_user_id:
        return False
    try:
        row = conn.execute(
            """
            SELECT lower(coalesce(service_mode, ''))
            FROM shorts_users
            WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
            LIMIT 1
            """,
            [clean_user_id],
        ).fetchone()
        return bool(row and str(row[0] or "").strip() == "autopilot")
    except Exception:
        return False


def _prepare_owner_job_payload(conn, user_id: Any, payload: Dict[str, Any], priority: Optional[int]) -> tuple[Dict[str, Any], Optional[int]]:
    next_payload = dict(payload or {})
    if _is_guest_user(conn, user_id):
        next_payload["job_origin"] = GUEST_JOB_ORIGIN
        priority = GUEST_JOB_PRIORITY
    elif str(next_payload.get("job_origin") or "").strip() == GUEST_JOB_ORIGIN:
        priority = GUEST_JOB_PRIORITY
    elif _is_autopilot_user(conn, user_id):
        next_payload["quota_exempt"] = True
        if not next_payload.get("made_by_admin"):
            next_payload["made_by_customer"] = True
    return next_payload, priority


def _refund_guest_render_if_reserved(conn, job_id: str) -> bool:
    row = conn.execute(
        f"SELECT user_id, payload_json FROM {JOBS_TABLE} WHERE id = ?",
        [job_id],
    ).fetchone()
    if not row:
        return False
    user_id = str(row[0] or "").strip()
    payload = _parse_json(row[1]) or {}
    if not bool(payload.get("guest_render_reserved")):
        return False
    if bool(payload.get("guest_render_refunded")):
        return False
    cols = table_columns(conn, "shorts_users")
    if "guest_render_count" not in cols or "is_guest" not in cols:
        return False
    next_payload = dict(payload)
    next_payload["guest_render_refunded"] = True
    conn.execute(
        """
        UPDATE shorts_users
        SET guest_render_count = GREATEST(COALESCE(guest_render_count, 0) - 1, 0)
        WHERE CAST(id AS VARCHAR) = CAST(? AS VARCHAR)
          AND COALESCE(is_guest, FALSE) = TRUE
        """,
        [user_id],
    )
    conn.execute(
        f"""
        UPDATE {JOBS_TABLE}
        SET payload_json = {_json_value_sql(conn)},
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        [_serialize_json(next_payload) or "{}", job_id],
    )
    return True


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _row_to_job(row: Any) -> Dict[str, Any]:
    return {
        "id": str(row[0]),
        "user_id": str(row[1]),
        "type": str(row[2]),
        "status": str(row[3]),
        "priority": int(row[4] or 0),
        "payload": _parse_json(row[5]) or {},
        "input_hash": row[6],
        "result": _parse_json(row[7]),
        "attempts": int(row[8] or 0),
        "max_attempts": int(row[9] or DEFAULT_MAX_ATTEMPTS),
        "error": row[10],
        "worker_id": row[11],
        "created_at": _iso(row[12]),
        "started_at": _iso(row[13]),
        "finished_at": _iso(row[14]),
        "updated_at": _iso(row[15]),
        "deferred_until": _iso(row[16]) if len(row) > 16 else None,
        "engine_used": str(row[17] or "") if len(row) > 17 else "",
        "detected_language": str(row[18] or "") if len(row) > 18 else "",
    }


def _job_select_sql() -> str:
    return f"""
        SELECT
            id,
            user_id,
            type,
            status,
            priority,
            payload_json,
            input_hash,
            result_json,
            attempts,
            max_attempts,
            error,
            worker_id,
            created_at,
            started_at,
            finished_at,
            updated_at
            ,deferred_until
            ,engine_used
            ,detected_language
        FROM {JOBS_TABLE}
    """


def ensure_render_jobs_schema(conn) -> None:
    ensure_usage_metering_schema(conn)
    json_type = _json_column_type(conn)
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {JOBS_TABLE} (
            id VARCHAR PRIMARY KEY,
            user_id VARCHAR NOT NULL,
            type VARCHAR NOT NULL,
            status VARCHAR NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            payload_json {json_type},
            input_hash VARCHAR,
            result_json {json_type},
            attempts INTEGER DEFAULT 0,
            max_attempts INTEGER DEFAULT 3,
            error TEXT,
            worker_id VARCHAR,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            timing_json {json_type}
            ,deferred_until TIMESTAMP
            ,engine_used VARCHAR
            ,detected_language VARCHAR
        )
        """
    )
    cols = table_columns(conn, JOBS_TABLE)
    extra_columns = [
        ("worker_id", "VARCHAR"),
        ("result_json", f"{json_type}"),
        ("attempts", "INTEGER DEFAULT 0"),
        ("max_attempts", "INTEGER DEFAULT 3"),
        ("error", "TEXT"),
        ("started_at", "TIMESTAMP"),
        ("finished_at", "TIMESTAMP"),
        ("updated_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ("input_hash", "VARCHAR"),
        ("deferred_until", "TIMESTAMP"),
        ("engine_used", "VARCHAR"),
        ("detected_language", "VARCHAR"),
    ]
    for column_name, definition in extra_columns:
        if column_name not in cols:
            conn.execute(f"ALTER TABLE {JOBS_TABLE} ADD COLUMN {column_name} {definition}")
    try:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{JOBS_TABLE}_status_priority_created ON {JOBS_TABLE}(status, priority, created_at)"
        )
    except Exception:
        pass
    try:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{JOBS_TABLE}_user_status ON {JOBS_TABLE}(user_id, status)"
        )
    except Exception:
        pass
    try:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{JOBS_TABLE}_input_hash ON {JOBS_TABLE}(input_hash)"
        )
    except Exception:
        pass
    conn.commit()


def build_input_hash(*, source_id: str, start: float, end: float, options: Dict[str, Any]) -> str:
    canonical = {
        "source_id": str(source_id or ""),
        "start": round(float(start or 0.0), 3),
        "end": round(float(end or 0.0), 3),
        "options": options or {},
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fetch_plan_settings(conn, user_id: str) -> Dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            COALESCE(p.render_priority, 0),
            COALESCE(p.max_concurrent_jobs, 1),
            COALESCE(su.plan_id, '')
        FROM shorts_users su
        LEFT JOIN shorts_storage_plans p ON p.plan_id = su.plan_id
        WHERE su.id = ?
        """,
        [user_id],
    ).fetchone()
    if not row:
        return {"render_priority": 0, "max_concurrent_jobs": 1, "plan_id": None}
    return {
        "render_priority": int(row[0] or 0),
        "max_concurrent_jobs": max(1, int(row[1] or 1)),
        "plan_id": row[2] or None,
    }


def _payload_origin_sql(conn, alias: str = "") -> str:
    column = f"{alias}.payload_json" if alias else "payload_json"
    if getattr(conn, "backend_name", "") == "postgres":
        return f"COALESCE({column}->>'job_origin', '')"
    return f"COALESCE(json_extract_string({column}, '$.job_origin'), '')"


def _discovery_job_clause(conn, alias: str = "") -> str:
    return f"{_payload_origin_sql(conn, alias)} = '{DISCOVERY_JOB_ORIGIN}'"


def _real_customer_user_sql(conn, user_expr: str) -> str:
    """Return a defensive SQL predicate for a real, signed-up customer."""
    user_columns = table_columns(conn, "shorts_users")
    account_signals = []
    if "service_mode" in user_columns:
        account_signals.append("COALESCE(su.service_mode, '') <> ''")
    if "password_hash" in user_columns:
        account_signals.append("COALESCE(su.password_hash, '') <> ''")
    if "google_sub" in user_columns:
        account_signals.append("COALESCE(su.google_sub, '') <> ''")
    if "last_login_at" in user_columns:
        account_signals.append("su.last_login_at IS NOT NULL")
    if "subscription_status" in user_columns:
        account_signals.append("LOWER(COALESCE(su.subscription_status, '')) = 'active'")
    account_sql = " OR ".join(account_signals) or "FALSE"
    role_guard = "LOWER(COALESCE(su.role, '')) <> 'admin'" if "role" in user_columns else "TRUE"
    guest_guard = "COALESCE(su.is_guest, FALSE) = FALSE" if "is_guest" in user_columns else "TRUE"

    lead_signal = "FALSE"
    lead_columns = table_columns(conn, "autopilot_leads")
    if {"user_id", "converted_at"}.issubset(lead_columns):
        lead_signal = f"""
            EXISTS (
                SELECT 1 FROM autopilot_leads al
                WHERE CAST(al.user_id AS VARCHAR) = CAST({user_expr} AS VARCHAR)
                  AND al.converted_at IS NOT NULL
            )
        """.strip()
    return f"""
        (
          EXISTS (
              SELECT 1 FROM shorts_users su
              WHERE CAST(su.id AS VARCHAR) = CAST({user_expr} AS VARCHAR)
                AND {role_guard}
                AND {guest_guard}
                AND ({account_sql})
          )
          OR ({lead_signal})
        )
    """.strip()


def _real_customer_media_exists_sql(conn) -> str:
    media_types = ", ".join(f"'{value}'" for value in DISCOVERY_MEDIA_JOB_TYPES)
    real_customer = _real_customer_user_sql(conn, "customer_jobs.user_id")
    discovery_origin = _payload_origin_sql(conn, "customer_jobs")
    return f"""
        EXISTS (
            SELECT 1
            FROM {JOBS_TABLE} customer_jobs
            WHERE customer_jobs.status IN ('{JOB_STATUS_QUEUED}', '{JOB_STATUS_PROCESSING}')
              AND customer_jobs.type IN ({media_types})
              AND {discovery_origin} NOT IN ('', '{DISCOVERY_JOB_ORIGIN}')
              AND ({real_customer})
        )
    """


def customer_media_gate_snapshot(conn) -> Dict[str, Any]:
    """Return real-customer media jobs that should pause discovery media."""
    media_types = ", ".join("?" for _ in DISCOVERY_MEDIA_JOB_TYPES)
    real_customer = _real_customer_user_sql(conn, "j.user_id")
    discovery_origin = _payload_origin_sql(conn, "j")
    rows = conn.execute(
        f"""
        SELECT CAST(j.id AS VARCHAR), j.created_at, j.started_at, j.status, j.type,
               j.updated_at, COALESCE(j.attempts, 0)
        FROM {JOBS_TABLE} j
        WHERE j.status IN (?, ?)
          AND j.type IN ({media_types})
          AND {discovery_origin} NOT IN ('', '{DISCOVERY_JOB_ORIGIN}')
          AND ({real_customer})
        ORDER BY j.created_at ASC, j.id ASC
        """,
        [JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, *DISCOVERY_MEDIA_JOB_TYPES],
    ).fetchall()
    origin = _payload_origin_sql(conn, "j")
    blank_rows = conn.execute(
        f"""
        SELECT CAST(j.id AS VARCHAR), j.type
        FROM {JOBS_TABLE} j
        WHERE j.status IN (?, ?)
          AND j.type IN ({media_types})
          AND {origin} = ''
        ORDER BY j.created_at ASC
        LIMIT 100
        """,
        [JOB_STATUS_QUEUED, JOB_STATUS_PROCESSING, *DISCOVERY_MEDIA_JOB_TYPES],
    ).fetchall()
    if blank_rows:
        global _blank_origin_warning_at
        now_monotonic = time.monotonic()
        with _blank_origin_warning_lock:
            if now_monotonic - _blank_origin_warning_at >= 600:
                logger.warning(
                    "Active media jobs have blank job_origin; classifying by account, not as customer: %s",
                    ", ".join(f"{row[0]}:{row[1]}" for row in blank_rows),
                )
                _blank_origin_warning_at = now_monotonic
    return {
        "blocked": bool(rows),
        "job_ids": [str(row[0]) for row in rows],
        "jobs": [
            {
                "id": str(row[0]),
                "created_at": row[1],
                "started_at": row[2],
                "status": str(row[3]),
                "type": str(row[4]),
                "updated_at": row[5],
                "attempts": int(row[6] or 0),
                "active_since": row[2] if int(row[6] or 0) > 1 and row[2] else row[1],
            }
            for row in rows
        ],
        "blank_origin_job_ids": [str(row[0]) for row in blank_rows],
    }


def customer_media_job_waiting(conn) -> bool:
    return bool(customer_media_gate_snapshot(conn)["blocked"])


def _mem_available_mb() -> int:
    if not os.path.exists("/proc/meminfo"):
        return 1 << 30
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return max(0, int(line.split()[1]) // 1024)
    except (FileNotFoundError, PermissionError, ValueError, OSError):
        logger.warning("Could not read MemAvailable before render claim", exc_info=True)
    return 0


def queued_customer_render_exists() -> bool:
    conn = get_db_readonly()
    try:
        row = conn.execute(
            f"""
            SELECT 1
            FROM {JOBS_TABLE}
            WHERE status = ?
              AND type = ?
              AND NOT ({_discovery_job_clause(conn)})
            LIMIT 1
            """,
            [JOB_STATUS_QUEUED, JOB_TYPE_RENDER_SHORT],
        ).fetchone()
        return bool(row)
    finally:
        conn.close()


def _fair_customer_order_sql(conn, candidate_alias: str = "candidate") -> str:
    fair_discovery = _discovery_job_clause(conn, "fair_jobs")
    candidate_discovery = _discovery_job_clause(conn, candidate_alias)
    return f"""
        CASE
          WHEN {candidate_alias}.type = '{JOB_TYPE_RENDER_SHORT}'
           AND NOT ({candidate_discovery})
          THEN COALESCE(
            (
              SELECT MAX(fair_jobs.started_at)
              FROM {JOBS_TABLE} fair_jobs
              WHERE fair_jobs.type = '{JOB_TYPE_RENDER_SHORT}'
                AND CAST(fair_jobs.user_id AS VARCHAR) = CAST({candidate_alias}.user_id AS VARCHAR)
                AND NOT ({fair_discovery})
                AND fair_jobs.started_at IS NOT NULL
            ),
            TIMESTAMP '1970-01-01'
          )
          ELSE {candidate_alias}.created_at
        END
    """


def _claim_capacity_available(conn, *, candidate_type: str) -> bool:
    processing_row = conn.execute(
        f"SELECT COUNT(*) FROM {JOBS_TABLE} WHERE status = ?",
        [JOB_STATUS_PROCESSING],
    ).fetchone()
    processing_jobs = int((processing_row[0] if processing_row else 0) or 0)
    if processing_jobs >= int(MAX_GLOBAL_CONCURRENT_JOBS):
        return False
    if candidate_type != JOB_TYPE_RENDER_SHORT:
        return True
    render_row = conn.execute(
        f"SELECT COUNT(*) FROM {JOBS_TABLE} WHERE status = ? AND type = ?",
        [JOB_STATUS_PROCESSING, JOB_TYPE_RENDER_SHORT],
    ).fetchone()
    processing_renders = int((render_row[0] if render_row else 0) or 0)
    if processing_renders < 1:
        return True
    available_mb = _mem_available_mb()
    if available_mb >= int(SECOND_RENDER_MIN_MEM_AVAILABLE_MB):
        return True
    logger.info(
        "Second render claim deferred MemAvailable=%sMB threshold=%sMB processing_renders=%s",
        available_mb,
        SECOND_RENDER_MIN_MEM_AVAILABLE_MB,
        processing_renders,
    )
    return False


def _count_user_processing(conn, user_id: str) -> int:
    row = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM {JOBS_TABLE}
        WHERE user_id = ?
          AND status = ?
        """,
        [user_id, JOB_STATUS_PROCESSING],
    ).fetchone()
    return int((row[0] if row else 0) or 0)


def count_processing_jobs() -> int:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        row = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM {JOBS_TABLE}
            WHERE status = ?
            """,
            [JOB_STATUS_PROCESSING],
        ).fetchone()
        conn.commit()
        return int((row[0] if row else 0) or 0)
    finally:
        conn.close()


def _find_job_by_hash(conn, *, user_id: str, input_hash: str, statuses: tuple[str, ...],
                      job_type=None, payload=None) -> Optional[Dict[str, Any]]:
    if not input_hash:
        return None
    placeholders = ", ".join("?" for _ in statuses)
    scope_sql = ""
    scope_params = []
    if job_type:
        scope_sql += " AND type = ?"
        scope_params.append(job_type)
    if job_type == JOB_TYPE_RENDER_SHORT:
        for key in ("video_pk", "brand_id", "source_video_id", "plan_index"):
            expr = (f"payload_json->>'{key}'" if getattr(conn, "backend_name", "") == "postgres"
                    else f"json_extract_string(payload_json, '$.{key}')")
            scope_sql += f" AND COALESCE({expr}, '') = ?"
            scope_params.append(str((payload or {}).get(key) or ""))
    row = conn.execute(
        f"""
        {_job_select_sql()}
        WHERE user_id = ?
          AND input_hash = ?
          AND status IN ({placeholders})
          {scope_sql}
        ORDER BY created_at DESC
        LIMIT 1
        """,
        [user_id, input_hash, *statuses, *scope_params],
    ).fetchone()
    return _row_to_job(row) if row else None


def validate_render_job_scope(job, conn=None):
    """A stored job may only run or expose results for its original tenant video."""
    from app.video_shorts.services.tenant_media import TenantMediaConflict
    payload = job.get("payload") or {}
    if not payload.get("video_pk") or not payload.get("source_video_id") or not job.get("user_id"):
        raise TenantMediaConflict("Render job has no complete tenant video identity")
    own_conn = conn is None
    if own_conn:
        conn = get_db_readonly()
    try:
        row = conn.execute("SELECT video_id, owner_user_id, brand_id FROM youtube_videos WHERE id = ? AND deleted_at IS NULL",
                           [int(payload["video_pk"])]).fetchone()
        if (not row or str(row[0]) != str(payload["source_video_id"])
                or str(row[1] or "") != str(job["user_id"])
                or str(row[2] or "") != str(payload.get("brand_id") or "")):
            raise TenantMediaConflict("Render job owner, brand, or video no longer matches")
    finally:
        if own_conn:
            conn.close()


def _invalidate_done_job_cache_entry(conn, job_id: str) -> None:
    if not job_id:
        return
    conn.execute(
        f"""
        UPDATE {JOBS_TABLE}
        SET input_hash = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        [job_id],
    )


def invalidate_done_job_cache(job_id: str) -> int:
    if not job_id:
        return 0
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        _invalidate_done_job_cache_entry(conn, job_id)
        conn.commit()
        return 1
    finally:
        conn.close()


def is_render_job_cache_valid(job: Dict[str, Any], *, conn=None) -> bool:
    if not isinstance(job, dict):
        return False
    job_type = str(job.get("type") or "").strip()
    if job_type == JOB_TYPE_PREVIEW_FRAME:
        video_id = str((job.get("payload") or {}).get("video_id") or "").strip()
        if not video_id:
            return False
        try:
            from app.video_shorts.routes import generation
            return generation._preview_frame_cache_path(video_id).is_file()
        except Exception:
            return False
    if job_type != JOB_TYPE_RENDER_SHORT:
        return True
    payload = job.get("payload") or {}
    source_video_id = str(payload.get("source_video_id") or "").strip()
    if not source_video_id:
        return False
    try:
        plan_index = int(payload.get("plan_index"))
    except Exception:
        return False
    try:
        from app.video_shorts.routes import generation

        validate_render_job_scope(job, conn)
        plan_entries = generation._load_plan_entries(
            source_video_id,
            video_pk=payload.get("video_pk"),
            owner_user_id=job.get("user_id"),
            brand_id=payload.get("brand_id"),
        ) or []
        target_entry = None
        for entry in plan_entries:
            try:
                if int(entry.get("plan_index") or 0) == plan_index:
                    target_entry = entry
                    break
            except Exception:
                continue
        if not target_entry:
            return False
        if target_entry.get("render_job_id") and str(target_entry["render_job_id"]) != str(job.get("id")):
            return False
        result_name = (job.get("result") or {}).get("clip_filename")
        if result_name and result_name != (target_entry.get("output_filename") or target_entry.get("clip_filename")):
            return False
        status = str(target_entry.get("status") or "").strip().lower()
        output_filename = str(target_entry.get("output_filename") or "").strip()
        if status not in {"created", "done"} or not output_filename:
            return False
        return bool(generation._short_exists(output_filename))
    except Exception:
        return False


def _queue_position(conn, job_id: str) -> Optional[int]:
    row = conn.execute(
        f"""
        SELECT priority, created_at, id, status
        FROM {JOBS_TABLE}
        WHERE id = ?
        """,
        [job_id],
    ).fetchone()
    if not row or row[3] != JOB_STATUS_QUEUED:
        return None
    priority, created_at, row_id = int(row[0] or 0), row[1], row[2]
    ahead = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM {JOBS_TABLE}
        WHERE status = ?
          AND (
                priority > ?
             OR (priority = ? AND created_at < ?)
             OR (priority = ? AND created_at = ? AND id < ?)
          )
        """,
        [JOB_STATUS_QUEUED, priority, priority, created_at, priority, created_at, row_id],
    ).fetchone()
    return int((ahead[0] if ahead else 0) or 0)


def get_job(job_id: str, *, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        sql = _job_select_sql()
        params: list[Any] = []
        if user_id:
            sql += " WHERE id = ? AND user_id = ?"
            params.extend([job_id, user_id])
        else:
            sql += " WHERE id = ?"
            params.append(job_id)
        row = conn.execute(sql, params).fetchone()
        if not row:
            conn.commit()
            return None
        job = _row_to_job(row)
        job["queue_position"] = _queue_position(conn, job_id)
        conn.commit()
        return job
    finally:
        conn.close()


def update_job_result(job_id: str, result: Dict[str, Any], *, touch_status: bool = False) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        if touch_status:
            conn.execute(
                f"""
                UPDATE {JOBS_TABLE}
                SET result_json = {_json_value_sql(conn)},
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                [_serialize_json(result) or "{}", job_id],
            )
        else:
            conn.execute(
                f"""
                UPDATE {JOBS_TABLE}
                SET result_json = {_json_value_sql(conn)},
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                [_serialize_json(result) or "{}", job_id],
            )
        conn.commit()
        return get_job(job_id) or {}
    finally:
        conn.close()


def update_job_payload(job_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        row = conn.execute(f"SELECT type, payload_json FROM {JOBS_TABLE} WHERE id = ?", [job_id]).fetchone()
        if row and row[0] == JOB_TYPE_RENDER_SHORT:
            old = _parse_json(row[1]) or {}
            if any(str(old.get(key) or "") != str(payload.get(key) or "")
                   for key in ("video_pk", "source_video_id", "brand_id", "plan_index")):
                raise ValueError("A render job's original video, brand and plan cannot change")
        conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET payload_json = {_json_value_sql(conn)},
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [_serialize_json(payload) or "{}", job_id],
        )
        conn.commit()
        return get_job(job_id) or {}
    finally:
        conn.close()


def enqueue_job(
    *,
    user_id: str,
    job_type: str,
    payload: Dict[str, Any],
    input_hash: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    priority: Optional[int] = None,
    reuse_completed: bool = True,
) -> Dict[str, Any]:
    conn = get_db()
    try:
        if job_type == JOB_TYPE_RENDER_SHORT:
            validate_render_job_scope({"user_id": user_id, "payload": payload}, conn)
            # Scope even callers that supplied a pre-cutover or incomplete hash.
            hash_scope = [input_hash, int(payload["video_pk"]), payload.get("brand_id"),
                          payload["source_video_id"], payload.get("plan_index")]
            if payload.get("made_by_admin"):
                hash_scope.append(ADMIN_JOB_ORIGIN)
            raw = json.dumps(hash_scope, separators=(",", ":"))
            input_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        ensure_render_jobs_schema(conn)
        payload, priority = _prepare_owner_job_payload(conn, user_id, payload, priority)
        existing_done = None
        if reuse_completed:
            existing_done = _find_job_by_hash(
                conn,
                user_id=user_id,
                input_hash=input_hash,
                statuses=(JOB_STATUS_DONE,),
                job_type=job_type,
                payload=payload,
            )
        if existing_done and job_type in {JOB_TYPE_RENDER_SHORT, JOB_TYPE_PREVIEW_FRAME} and not is_render_job_cache_valid(existing_done, conn=conn):
            _invalidate_done_job_cache_entry(conn, existing_done["id"])
            existing_done = None
        if existing_done:
            existing_done["cached"] = True
            existing_done["queue_position"] = None
            conn.commit()
            return {"kind": "cached", "job": existing_done}
        existing_active = _find_job_by_hash(
            conn,
            user_id=user_id,
            input_hash=input_hash,
            statuses=ACTIVE_JOB_STATUSES,
            job_type=job_type, payload=payload,
        )
        if existing_active:
            existing_active["queue_position"] = _queue_position(conn, existing_active["id"])
            conn.commit()
            return {"kind": "existing", "job": existing_active}

        plan = _fetch_plan_settings(conn, user_id)
        job_priority = plan["render_priority"] if priority is None else int(priority)

        job_id = str(uuid4())
        payload_json = _serialize_json(payload) or "{}"
        conn.execute(
            f"""
            INSERT INTO {JOBS_TABLE} (
                id,
                user_id,
                type,
                status,
                priority,
                payload_json,
                input_hash,
                attempts,
                max_attempts,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, {_json_value_sql(conn)}, ?, 0, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            [
                job_id,
                user_id,
                job_type,
                JOB_STATUS_QUEUED,
                job_priority,
                payload_json,
                input_hash,
                max(1, int(max_attempts or DEFAULT_MAX_ATTEMPTS)),
            ],
        )
        row = conn.execute(
            f"{_job_select_sql()} WHERE id = ?",
            [job_id],
        ).fetchone()
        job = _row_to_job(row) if row else {"id": job_id}
        job["queue_position"] = _queue_position(conn, job_id)
        conn.commit()
        return {"kind": "queued", "job": job}
    finally:
        conn.close()


def enqueue_worker_job(
    *,
    user_id: str,
    job_type: str,
    payload: Dict[str, Any],
    input_hash: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    priority: Optional[int] = None,
) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        payload, priority = _prepare_owner_job_payload(conn, user_id, payload, priority)
        existing_done = _find_job_by_hash(
            conn,
            user_id=user_id,
            input_hash=input_hash,
            statuses=(JOB_STATUS_DONE,),
            job_type=job_type,
            payload=payload,
        )
        if existing_done and job_type == JOB_TYPE_PREVIEW_FRAME and not is_render_job_cache_valid(existing_done, conn=conn):
            _invalidate_done_job_cache_entry(conn, existing_done["id"])
            existing_done = None
        if existing_done:
            existing_done["cached"] = True
            existing_done["queue_position"] = None
            conn.commit()
            return {"kind": "cached", "job": existing_done}
        existing_active = _find_job_by_hash(
            conn,
            user_id=user_id,
            input_hash=input_hash,
            statuses=ACTIVE_JOB_STATUSES,
        )
        if existing_active:
            existing_active["queue_position"] = _queue_position(conn, existing_active["id"])
            conn.commit()
            return {"kind": "existing", "job": existing_active}

        job_id = str(uuid4())
        payload_json = _serialize_json(payload) or "{}"
        # Non-render ingestion jobs should still use the existing worker/jobs
        # table, but must not depend on render-plan quota lookups.
        conn.execute(
            f"""
            INSERT INTO {JOBS_TABLE} (
                id,
                user_id,
                type,
                status,
                priority,
                payload_json,
                input_hash,
                attempts,
                max_attempts,
                created_at,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, {_json_value_sql(conn)}, ?, 0, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            [
                job_id,
                user_id,
                job_type,
                JOB_STATUS_QUEUED,
                int(priority or 0),
                payload_json,
                input_hash,
                max(1, int(max_attempts or DEFAULT_MAX_ATTEMPTS)),
            ],
        )
        row = conn.execute(
            f"{_job_select_sql()} WHERE id = ?",
            [job_id],
        ).fetchone()
        job = _row_to_job(row) if row else {"id": job_id}
        job["queue_position"] = _queue_position(conn, job_id)
        conn.commit()
        return {"kind": "queued", "job": job}
    finally:
        conn.close()


def enqueue_preview_frame_job(
    *,
    owner_user_id: str,
    brand_id: str,
    video_pk: int,
    source_key: str,
    duration_seconds: Any = None,
    clip_start_seconds: Any = None,
    clip_end_seconds: Any = None,
    job_origin: Optional[str] = None,
    parent_job_id: Optional[str] = None,
    priority: int = 90,
) -> Dict[str, Any]:
    """Resolve a preview source inside its tenant scope, then enqueue it idempotently."""
    owner_user_id = str(owner_user_id or "").strip()
    brand_id = str(brand_id or "").strip()
    source_key = str(source_key or "").strip().lstrip("/")
    if not owner_user_id or not brand_id or not video_pk or not source_key:
        return {"kind": "invalid_scope"}

    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        row = conn.execute(
            """
            SELECT video_id, duration_seconds
            FROM youtube_videos
            WHERE id = ? AND owner_user_id = ? AND brand_id = ?
            """,
            [int(video_pk), owner_user_id, brand_id],
        ).fetchone()
        if not row:
            conn.commit()
            return {"kind": "not_found"}
        video_id = str(row[0] or "").strip()
        expected_prefix = f"videos/{video_id}."
        if not video_id or not source_key.startswith(expected_prefix) or "/" in source_key[len("videos/") :]:
            conn.commit()
            return {"kind": "source_mismatch"}
        resolved_duration = duration_seconds if duration_seconds is not None else row[1]
    finally:
        conn.close()

    def _hash_time(value: Any) -> str:
        try:
            return f"{float(value):.3f}"
        except Exception:
            return ""

    input_hash = hashlib.sha256(
        (
            f"preview-frame:{owner_user_id}:{brand_id}:{int(video_pk)}:{video_id}:{source_key}:"
            f"{_hash_time(clip_start_seconds)}:{_hash_time(clip_end_seconds)}"
        ).encode("utf-8")
    ).hexdigest()
    return enqueue_worker_job(
        user_id=owner_user_id,
        job_type=JOB_TYPE_PREVIEW_FRAME,
        payload={
            "video_pk": int(video_pk),
            "video_id": video_id,
            "source_key": source_key,
            "owner_user_id": owner_user_id,
            "brand_id": brand_id,
            "duration_seconds": resolved_duration,
            "clip_start_seconds": clip_start_seconds,
            "clip_end_seconds": clip_end_seconds,
            "job_origin": str(job_origin or "").strip() or None,
            "parent_job_id": str(parent_job_id or "").strip() or None,
        },
        input_hash=input_hash,
        priority=priority,
    )


def enqueue_admin_proxy_transcript_job(
    *,
    owner_user_id: str,
    brand_id: str,
    video_pk: int,
    acting_admin_id: str,
    job_origin: Optional[str] = None,
    priority: Optional[int] = None,
) -> Dict[str, Any]:
    """Atomically reserve a source for proxy audio transcription and enqueue it.

    Reserving the row in the same transaction keeps the local downloader, which
    only claims ``pending`` rows, from starting a full-video download concurrently.
    """
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        source_row = conn.execute(
            """
            SELECT video_id, video_url, duration_seconds, download_status
            FROM youtube_videos
            WHERE id = ? AND owner_user_id = ? AND brand_id = ?
            """,
            [video_pk, owner_user_id, brand_id],
        ).fetchone()
        if not source_row:
            conn.commit()
            return {"kind": "not_found"}

        video_id = str(source_row[0] or "").strip()
        video_url = str(source_row[1] or "").strip()
        previous_status = str(source_row[3] or "pending").strip().lower() or "pending"
        if not video_id or not video_url or previous_status == "downloaded":
            conn.commit()
            return {"kind": "not_eligible", "previous_status": previous_status}

        input_hash = build_input_hash(
            source_id=video_id,
            start=0,
            end=0,
            options={"job_type": JOB_TYPE_ADMIN_PROXY_TRANSCRIPT, "brand_id": str(brand_id)},
        )
        existing_done = _find_job_by_hash(
            conn,
            user_id=owner_user_id,
            input_hash=input_hash,
            statuses=(JOB_STATUS_DONE,),
        )
        if existing_done:
            existing_done["cached"] = True
            existing_done["queue_position"] = None
            conn.commit()
            return {"kind": "cached", "job": existing_done}
        existing_active = _find_job_by_hash(
            conn,
            user_id=owner_user_id,
            input_hash=input_hash,
            statuses=ACTIVE_JOB_STATUSES,
        )
        if existing_active:
            existing_active["queue_position"] = _queue_position(conn, existing_active["id"])
            conn.commit()
            return {"kind": "existing", "job": existing_active}

        reserved = conn.execute(
            """
            UPDATE youtube_videos
            SET download_status = 'audio_transcribing', last_checked_at = CURRENT_TIMESTAMP
            WHERE id = ?
              AND owner_user_id = ?
              AND brand_id = ?
              AND lower(coalesce(download_status, 'pending')) != 'downloaded'
            """,
            [video_pk, owner_user_id, brand_id],
        )
        if getattr(reserved, "rowcount", 1) == 0:
            conn.commit()
            return {"kind": "not_eligible", "previous_status": previous_status}

        job_id = str(uuid4())
        payload = {
            "video_pk": int(video_pk),
            "video_id": video_id,
            "video_url": video_url,
            "brand_id": str(brand_id),
            "owner_user_id": str(owner_user_id),
            "acting_admin_id": str(acting_admin_id),
            "duration_seconds": source_row[2],
            "previous_download_status": previous_status,
        }
        if job_origin:
            payload["job_origin"] = str(job_origin)
        conn.execute(
            f"""
            INSERT INTO {JOBS_TABLE} (
                id, user_id, type, status, priority, payload_json, input_hash,
                attempts, max_attempts, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, {_json_value_sql(conn)}, ?, 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            [
                job_id,
                owner_user_id,
                JOB_TYPE_ADMIN_PROXY_TRANSCRIPT,
                JOB_STATUS_QUEUED,
                int(priority or 0),
                _serialize_json(payload) or "{}",
                input_hash,
            ],
        )
        row = conn.execute(f"{_job_select_sql()} WHERE id = ?", [job_id]).fetchone()
        job = _row_to_job(row) if row else {"id": job_id}
        job["queue_position"] = _queue_position(conn, job_id)
        conn.commit()
        return {"kind": "queued", "job": job}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def enqueue_render_job(
    *,
    user_id: str,
    payload: Dict[str, Any],
    input_hash: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    priority: Optional[int] = None,
    reuse_completed: bool = True,
) -> Dict[str, Any]:
    return enqueue_job(
        user_id=user_id,
        job_type=JOB_TYPE_RENDER_SHORT,
        payload=payload,
        input_hash=input_hash,
        max_attempts=max_attempts,
        priority=priority,
        reuse_completed=reuse_completed,
    )


def enqueue_cover_job(
    *,
    user_id: str,
    payload: Dict[str, Any],
    input_hash: str,
    priority: Optional[int] = None,
) -> Dict[str, Any]:
    # Cover jobs use the same durable video identity contract as renders.
    validate_render_job_scope({"user_id": user_id, "payload": payload})
    return enqueue_job(
        user_id=user_id,
        job_type=JOB_TYPE_GENERATE_COVER,
        payload=payload,
        input_hash=input_hash,
        max_attempts=2,
        priority=priority,
    )


def claim_next_job(
    worker_id: str,
    *,
    job_type: Optional[str] = None,
    customer_only: bool = False,
    discovery_only: bool = False,
    exclude_job_types: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    if customer_only and discovery_only:
        raise ValueError("claim_next_job cannot be both customer_only and discovery_only")
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        conn.execute(
            f"""UPDATE {JOBS_TABLE}
                   SET status=?, error=NULL, updated_at=CURRENT_TIMESTAMP
                 WHERE status=? AND deferred_until IS NOT NULL
                   AND deferred_until<=CURRENT_TIMESTAMP""",
            [JOB_STATUS_QUEUED, JOB_STATUS_DEFERRED],
        )
        backend_name = getattr(conn, "backend_name", "")
        job_type_clause = ""
        params: list[Any] = []
        if job_type:
            job_type_clause = "AND candidate.type = ?"
            params.append(job_type)
        excluded_types = tuple(dict.fromkeys(str(item) for item in (exclude_job_types or ()) if item))
        excluded_type_clause = ""
        if excluded_types:
            excluded_type_clause = f"AND candidate.type NOT IN ({', '.join('?' for _ in excluded_types)})"
            params.extend(excluded_types)
        if backend_name == "postgres":
            conn.execute("SELECT pg_advisory_xact_lock(746192441)")
            discovery_clause = _discovery_job_clause(conn, "candidate")
            auto_clause = _auto_job_clause(conn, "candidate")
            guest_clause = _guest_job_clause(conn, "candidate")
            customer_initiated_clause = _customer_initiated_job_clause(conn, "candidate")
            customer_media_exists = _real_customer_media_exists_sql(conn)
            discovery_media_types = ", ".join(f"'{value}'" for value in DISCOVERY_MEDIA_JOB_TYPES)
            fair_order = _fair_customer_order_sql(conn)
            billing_paused_clause = _autopilot_billing_paused_clause(conn, "candidate")
            origin_clause = ""
            if customer_only:
                origin_clause = f"AND NOT ({discovery_clause})"
            elif discovery_only:
                origin_clause = f"AND ({discovery_clause})"
            row = conn.execute(
                f"""
                SELECT candidate.id, candidate.type
                FROM {JOBS_TABLE} candidate
                WHERE candidate.status = ?
                  {job_type_clause}
                  {excluded_type_clause}
                  {origin_clause}
                  AND NOT (
                    {discovery_clause}
                    AND candidate.type IN ({discovery_media_types})
                    AND {customer_media_exists}
                  )
                  AND NOT ({billing_paused_clause})
                ORDER BY
                  CASE
                    WHEN {customer_initiated_clause} THEN -1
                    WHEN {discovery_clause} THEN 3
                    WHEN {guest_clause} THEN 2
                    WHEN {auto_clause} THEN 1
                    ELSE 0
                  END ASC,
                  candidate.priority DESC,
                  {fair_order} ASC,
                  candidate.created_at ASC,
                  candidate.id ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """,
                [
                    JOB_STATUS_QUEUED,
                    *params,
                ],
            ).fetchone()
            if not row:
                conn.commit()
                return None
            job_id, candidate_type = row[0], str(row[1] or "")
            if not _claim_capacity_available(conn, candidate_type=candidate_type):
                conn.commit()
                return None
            updated = conn.execute(
                f"""
                UPDATE {JOBS_TABLE}
                SET status = ?,
                    worker_id = ?,
                    deferred_until = NULL,
                    started_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP,
                    attempts = COALESCE(attempts, 0) + 1
                WHERE id = ?
                RETURNING
                    id,
                    user_id,
                    type,
                    status,
                    priority,
                    payload_json,
                    input_hash,
                    result_json,
                    attempts,
                    max_attempts,
                    error,
                    worker_id,
                    created_at,
                    started_at,
                    finished_at,
                    updated_at
                """,
                [JOB_STATUS_PROCESSING, worker_id, job_id],
            ).fetchone()
            concurrent_row = conn.execute(
                f"SELECT COUNT(*) FROM {JOBS_TABLE} WHERE status = ?",
                [JOB_STATUS_PROCESSING],
            ).fetchone()
            conn.commit()
            claimed = _row_to_job(updated) if updated else None
            if claimed is not None:
                claimed["_timing_concurrent_jobs"] = int((concurrent_row[0] if concurrent_row else 0) or 0)
            return claimed

        with _duckdb_claim_lock:
            discovery_clause = _discovery_job_clause(conn, "candidate")
            auto_clause = _auto_job_clause(conn, "candidate")
            guest_clause = _guest_job_clause(conn, "candidate")
            customer_initiated_clause = _customer_initiated_job_clause(conn, "candidate")
            customer_media_exists = _real_customer_media_exists_sql(conn)
            discovery_media_types = ", ".join(f"'{value}'" for value in DISCOVERY_MEDIA_JOB_TYPES)
            fair_order = _fair_customer_order_sql(conn)
            billing_paused_clause = _autopilot_billing_paused_clause(conn, "candidate")
            origin_clause = ""
            if customer_only:
                origin_clause = f"AND NOT ({discovery_clause})"
            elif discovery_only:
                origin_clause = f"AND ({discovery_clause})"
            row = conn.execute(
                f"""
                SELECT candidate.id, candidate.type
                FROM {JOBS_TABLE} candidate
                WHERE candidate.status = ?
                  {job_type_clause}
                  {excluded_type_clause}
                  {origin_clause}
                  AND NOT (
                    {discovery_clause}
                    AND candidate.type IN ({discovery_media_types})
                    AND {customer_media_exists}
                  )
                  AND NOT ({billing_paused_clause})
                ORDER BY
                  CASE
                    WHEN {customer_initiated_clause} THEN -1
                    WHEN {discovery_clause} THEN 3
                    WHEN {guest_clause} THEN 2
                    WHEN {auto_clause} THEN 1
                    ELSE 0
                  END ASC,
                  candidate.priority DESC,
                  {fair_order} ASC,
                  candidate.created_at ASC,
                  candidate.id ASC
                LIMIT 1
                """,
                [
                    JOB_STATUS_QUEUED,
                    *params,
                ],
            ).fetchone()
            if not row:
                conn.commit()
                return None
            job_id, candidate_type = row[0], str(row[1] or "")
            if not _claim_capacity_available(conn, candidate_type=candidate_type):
                conn.commit()
                return None
            conn.execute(
                f"""
                UPDATE {JOBS_TABLE}
                SET status = ?,
                    worker_id = ?,
                    deferred_until = NULL,
                    started_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP,
                    attempts = COALESCE(attempts, 0) + 1
                WHERE id = ?
                """,
                [JOB_STATUS_PROCESSING, worker_id, job_id],
            )
            conn.commit()
            claimed = get_job(job_id)
            if claimed is not None:
                count_row = conn.execute(
                    f"SELECT COUNT(*) FROM {JOBS_TABLE} WHERE status = ?",
                    [JOB_STATUS_PROCESSING],
                ).fetchone()
                claimed["_timing_concurrent_jobs"] = int((count_row[0] if count_row else 0) or 0)
            return claimed
    finally:
        conn.close()


def mark_job_done(job_id: str, result: Dict[str, Any], *, timing_json: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET status = ?,
                result_json = {_json_value_sql(conn)},
                timing_json = {_json_value_sql(conn)},
                error = NULL,
                finished_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [JOB_STATUS_DONE, _serialize_json(result) or "{}", _serialize_timing(timing_json), job_id],
        )
        conn.commit()
        return get_job(job_id) or {}
    finally:
        conn.close()


def _restore_discovery_email_claims(job_id: str, job_type: str) -> None:
    if str(job_type or "") != JOB_TYPE_ENRICH_DISCOVERY_EMAILS:
        return
    try:
        from app.video_shorts.services.discovery_email_enrichment import restore_claimed_discovery_leads

        restored = restore_claimed_discovery_leads(job_id)
        if restored:
            logger.warning("Restored %s discovery email lead(s) for job_id=%s", restored, job_id)
    except Exception:
        logger.exception("Could not restore discovery email leads for job_id=%s", job_id)


def requeue_job(job_id: str, error: str, *, timing_accumulator: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    conn = get_db()
    job_type = ""
    try:
        ensure_render_jobs_schema(conn)
        type_row = conn.execute(f"SELECT type FROM {JOBS_TABLE} WHERE id = ?", [job_id]).fetchone()
        job_type = str(type_row[0] or "") if type_row else ""
        conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET status = ?,
                error = ?,
                result_json = COALESCE({_json_value_sql(conn)}, result_json),
                worker_id = NULL,
                started_at = NULL,
                finished_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [
                JOB_STATUS_QUEUED,
                str(error or "").strip()[:4000],
                _serialize_timing({"_timing_accumulator": timing_accumulator}) if timing_accumulator else None,
                job_id,
            ],
        )
        conn.commit()
    finally:
        conn.close()
    _restore_discovery_email_claims(job_id, job_type)
    return get_job(job_id) or {}


def mark_job_deferred(job_id: str, error: str, deferred_until: datetime) -> Dict[str, Any]:
    """Pause a quota-blocked job without consuming an attempt or sending an alert."""
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        conn.execute(
            f"""UPDATE {JOBS_TABLE}
                   SET status=?, error=?, deferred_until=?, worker_id=NULL,
                       started_at=NULL, finished_at=NULL,
                       attempts=CASE WHEN COALESCE(attempts,0)>0 THEN attempts-1 ELSE 0 END,
                       updated_at=CURRENT_TIMESTAMP
                 WHERE id=?""",
            [
                JOB_STATUS_DEFERRED,
                str(error or "YouTube quota exhausted; deferred.").strip()[:4000],
                deferred_until,
                job_id,
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return get_job(job_id) or {}


def mark_job_failed(
    job_id: str,
    error: str,
    *,
    release_reservation: bool = True,
    timing_json: Optional[Dict[str, Any]] = None,
    notify_admin: bool = False,
) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        row = conn.execute(
            f"SELECT user_id, payload_json, type, status FROM {JOBS_TABLE} WHERE id = ?",
            [job_id],
        ).fetchone()
        user_id = str(row[0]) if row and row[0] else None
        payload = _parse_json(row[1]) if row and len(row) > 1 else {}
        job_type = str(row[2] or "") if row and len(row) > 2 else ""
        previous_status = str(row[3] or "") if row and len(row) > 3 else ""
        quota_exempt = bool(
            (payload or {}).get("auto_render_quota_exempt")
            or (payload or {}).get("quota_exempt")
        )
        _refund_guest_render_if_reserved(conn, job_id)
        conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET status = ?,
                error = ?,
                timing_json = {_json_value_sql(conn)},
                finished_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [JOB_STATUS_FAILED, str(error or "").strip()[:4000], _serialize_timing(timing_json), job_id],
        )
        conn.commit()
    finally:
        conn.close()
    _restore_discovery_email_claims(job_id, job_type)
    if release_reservation and user_id and not quota_exempt:
        release_export(user_id)
    failed_job = get_job(job_id) or {}
    if notify_admin and previous_status != JOB_STATUS_FAILED:
        _send_admin_job_failure_alert(failed_job, str(error or "").strip())
    return failed_job


def _send_admin_job_failure_alert(job: Dict[str, Any], error: str) -> None:
    payload = job.get("payload") or {}
    origin = str(payload.get("job_origin") or "").strip().lower()
    user_id = str(job.get("user_id") or "").strip()
    brand_id = str(payload.get("brand_id") or "").strip()
    is_customer = origin in {ADMIN_JOB_ORIGIN, CUSTOMER_JOB_ORIGIN, AUTO_RENDER_JOB_ORIGIN}
    brand_name = brand_id
    if user_id:
        conn = get_db_readonly()
        try:
            user_columns = table_columns(conn, "shorts_users")
            if "service_mode" in user_columns:
                user_row = conn.execute(
                    "SELECT lower(COALESCE(service_mode, '')) FROM shorts_users WHERE CAST(id AS VARCHAR) = ? LIMIT 1",
                    [user_id],
                ).fetchone()
                is_customer = is_customer or bool(user_row and str(user_row[0] or "") == "autopilot")
            if brand_id and "name" in table_columns(conn, "shorts_brands"):
                brand_row = conn.execute(
                    "SELECT COALESCE(name, '') FROM shorts_brands WHERE CAST(id AS VARCHAR) = ? LIMIT 1",
                    [brand_id],
                ).fetchone()
                if brand_row and brand_row[0]:
                    brand_name = str(brand_row[0])
        finally:
            conn.close()
    if not is_customer:
        return
    session_id = str(payload.get("video_pk") or payload.get("quick_session_id") or "unknown").strip()
    job_type = str(job.get("type") or "unknown").strip()
    clean_error = str(error or "Unknown failure").strip()
    text = (
        "A customer/admin job failed.\n\n"
        f"Session: {session_id}\nBrand: {brand_name or brand_id or 'unknown'}\n"
        f"Job type: {job_type}\nJob id: {job.get('id')}\nLast error: {clean_error}"
    )
    html_body = (
        "<p>A customer/admin job failed.</p><ul>"
        f"<li><strong>Session:</strong> {html.escape(session_id)}</li>"
        f"<li><strong>Brand:</strong> {html.escape(brand_name or brand_id or 'unknown')}</li>"
        f"<li><strong>Job type:</strong> {html.escape(job_type)}</li>"
        f"<li><strong>Job id:</strong> {html.escape(str(job.get('id') or ''))}</li>"
        f"<li><strong>Last error:</strong> {html.escape(clean_error)}</li></ul>"
    )
    try:
        send_resend_email(
            to_email=(os.getenv("ADMIN_NOTIFICATION_EMAIL") or "info@mintistudio.com").strip(),
            subject=f"Minti job failed: {job_type} · session {session_id}",
            html=html_body,
            text=text,
            error_message="Job failure alert could not be sent.",
        )
    except Exception:
        logger.exception("Admin job failure alert failed job_id=%s", job.get("id"))


def cancel_job(job_id: str, error: Optional[str] = None) -> Dict[str, Any]:
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        _refund_guest_render_if_reserved(conn, job_id)
        conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET status = ?,
                error = ?,
                finished_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            [JOB_STATUS_CANCELLED, str(error or "").strip()[:4000] or None, job_id],
        )
        conn.commit()
        return get_job(job_id) or {}
    finally:
        conn.close()


def requeue_timed_out_jobs(*, timeout_seconds: int) -> Dict[str, int]:
    cutoff = _utc_now() - timedelta(seconds=max(1, int(timeout_seconds or 0)))
    conn = get_db()
    requeued = 0
    failed = 0
    try:
        ensure_render_jobs_schema(conn)
        rows = conn.execute(
            f"""
            {_job_select_sql()}
            WHERE status = ?
              AND COALESCE(updated_at, started_at, created_at) < ?
            ORDER BY started_at ASC
            """,
            [JOB_STATUS_PROCESSING, cutoff],
        ).fetchall()
        conn.commit()
    finally:
        conn.close()
    for row in rows:
        job = _row_to_job(row)
        if worker_pid_is_alive(job, socket.gethostname()) is True:
            continue
        latest = get_job(job["id"])
        if not latest or not job_heartbeat_is_stale(latest, cutoff):
            continue
        if job["attempts"] >= job["max_attempts"]:
            mark_job_failed(job["id"], "Job timed out and exhausted retries.", notify_admin=True)
            failed += 1
        else:
            requeue_job(job["id"], "Job timed out; requeued automatically.")
            requeued += 1
    return {"requeued": requeued, "failed": failed}


def _local_dead_worker_job(row: Any, local_hostname: str) -> Optional[Dict[str, Any]]:
    job = _row_to_job(row)
    return job if worker_pid_is_alive(job, local_hostname) is False else None


def worker_pid_is_alive(job: Dict[str, Any], local_hostname: str) -> Optional[bool]:
    """Return PID liveness for a locally-owned job; None for non-local/unknown owners."""
    worker_id = str(job.get("worker_id") or "").strip()
    if ":" not in worker_id:
        return None
    worker_host, worker_pid_text = worker_id.rsplit(":", 1)
    if worker_host != local_hostname:
        return None
    try:
        worker_pid = int(worker_pid_text)
    except (TypeError, ValueError):
        return None
    try:
        os.kill(worker_pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def job_heartbeat_is_stale(job: Dict[str, Any], cutoff: datetime) -> bool:
    value = job.get("updated_at") or job.get("started_at") or job.get("created_at")
    if not value:
        return True
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        except (TypeError, ValueError):
            return True
    if getattr(value, "tzinfo", None) is not None:
        value = value.replace(tzinfo=None)
    return value < cutoff


def touch_job_heartbeat(job_id: str, worker_id: str) -> bool:
    """Refresh one processing job only while it is still owned by this worker."""
    conn = get_db()
    try:
        updated = conn.execute(
            f"""
            UPDATE {JOBS_TABLE}
            SET updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = ? AND worker_id = ?
            """,
            [job_id, JOB_STATUS_PROCESSING, worker_id],
        )
        conn.commit()
        return getattr(updated, "rowcount", 1) != 0
    finally:
        conn.close()


@contextmanager
def render_job_heartbeat(job_id: str, worker_id: str, *, interval_seconds: int = 60):
    """Keep a render's updated_at fresh without sharing its render DB connection."""
    stop_event = threading.Event()

    def _beat() -> None:
        while not stop_event.wait(max(1, int(interval_seconds))):
            try:
                if not touch_job_heartbeat(job_id, worker_id):
                    return
            except Exception:
                logger.warning("Render job heartbeat failed job_id=%s", job_id, exc_info=True)

    thread = threading.Thread(target=_beat, name=f"render-heartbeat-{job_id[:8]}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop_event.set()
        thread.join(timeout=1.0)


def requeue_dead_local_worker_jobs() -> Dict[str, int]:
    """Recover processing jobs owned by worker PIDs that no longer exist on this host."""
    local_hostname = socket.gethostname()
    conn = get_db()
    requeued = 0
    failed = 0
    try:
        ensure_render_jobs_schema(conn)
        rows = conn.execute(
            f"""
            {_job_select_sql()}
            WHERE status = ?
              AND worker_id IS NOT NULL
            ORDER BY started_at IS NULL, started_at ASC, created_at ASC
            """,
            [JOB_STATUS_PROCESSING],
        ).fetchall()
        conn.commit()
    finally:
        conn.close()
    for row in rows:
        job = _local_dead_worker_job(row, local_hostname)
        if not job:
            continue
        if job["attempts"] >= job["max_attempts"]:
            mark_job_failed(job["id"], "Job worker exited and exhausted retries.", notify_admin=True)
            failed += 1
        else:
            requeue_job(job["id"], "Job worker exited; requeued automatically.")
            requeued += 1
    return {"requeued": requeued, "failed": failed}


def recover_processing_discovery_jobs_on_startup() -> Dict[str, int]:
    """Recover discovery demo jobs left processing by a previous discovery worker process."""
    conn = get_db()
    try:
        ensure_render_jobs_schema(conn)
        rows = conn.execute(
            f"""
            {_job_select_sql()}
            WHERE status = ?
              AND ({_discovery_job_clause(conn)})
            ORDER BY started_at IS NULL, started_at ASC, created_at ASC
            """,
            [JOB_STATUS_PROCESSING],
        ).fetchall()
        conn.commit()
    finally:
        conn.close()

    requeued = 0
    failed = 0
    for row in rows:
        job = _row_to_job(row)
        if int(job.get("attempts") or 0) >= 2:
            mark_job_failed(job["id"], "Discovery worker restarted while processing; retry already used.")
            failed += 1
        else:
            requeue_job(job["id"], "Discovery worker restarted while processing; requeued automatically.")
            requeued += 1
    return {"requeued": requeued, "failed": failed}


def finalize_job_success(job_id: str) -> Dict[str, Any]:
    job = get_job(job_id)
    if job and job.get("user_id"):
        finalize_export(job["user_id"])
    return job or {}


def clear_done_job_cache_for_plan(*, user_id: str, source_video_id: str, plan_index: int, video_pk=None, brand_id=None) -> int:
    if not user_id or not source_video_id:
        return 0
    conn = get_db()
    cleared = 0
    try:
        ensure_render_jobs_schema(conn)
        rows = conn.execute(
            f"""
            {_job_select_sql()}
            WHERE user_id = ?
              AND status = ?
            ORDER BY created_at DESC
            """,
            [user_id, JOB_STATUS_DONE],
        ).fetchall()
        matching_ids = []
        for row in rows:
            job = _row_to_job(row)
            payload = job.get("payload") or {}
            try:
                payload_plan_index = int(payload.get("plan_index"))
            except Exception:
                continue
            if str(payload.get("source_video_id") or "").strip() != str(source_video_id).strip():
                continue
            if payload_plan_index != int(plan_index):
                continue
            if video_pk is not None and (str(payload.get("video_pk") or "") != str(video_pk)
                    or str(payload.get("brand_id") or "") != str(brand_id or "")):
                continue
            matching_ids.append(job["id"])
        for job_id in matching_ids:
            conn.execute(
                f"""
                UPDATE {JOBS_TABLE}
                SET input_hash = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                [job_id],
            )
            cleared += 1
        conn.commit()
        return cleared
    finally:
        conn.close()


def clear_done_job_cache_for_videos(*, user_id: str, source_video_ids: list[str]) -> int:
    normalized_ids = {str(video_id or "").strip() for video_id in source_video_ids if str(video_id or "").strip()}
    if not user_id or not normalized_ids:
        return 0
    conn = get_db()
    cleared = 0
    try:
        ensure_render_jobs_schema(conn)
        rows = conn.execute(
            f"""
            {_job_select_sql()}
            WHERE user_id = ?
              AND status = ?
            ORDER BY created_at DESC
            """,
            [user_id, JOB_STATUS_DONE],
        ).fetchall()
        matching_ids = []
        for row in rows:
            job = _row_to_job(row)
            payload = job.get("payload") or {}
            if str(payload.get("source_video_id") or "").strip() not in normalized_ids:
                continue
            matching_ids.append(job["id"])
        for job_id in matching_ids:
            _invalidate_done_job_cache_entry(conn, job_id)
            cleared += 1
        conn.commit()
        return cleared
    finally:
        conn.close()
