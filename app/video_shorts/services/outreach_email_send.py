from __future__ import annotations

import json
import os
from app.video_shorts.services import outreach_limits
import smtplib
import ssl
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.generator import BytesGenerator
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from html import escape
from io import BytesIO
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import current_app

from app.video_shorts.services.db import get_db, table_columns
from app.video_shorts.services.email_verification import send_resend_email
from app.video_shorts.services.lead_pipeline import record_lead_pipeline_event
from app.video_shorts.services.outreach_followup_buckets import load_current_outreach_bucket
from app.video_shorts.services.outreach_email_templates import (
    S1_TEMPLATE_STANDARD,
    normalize_s1_template,
    normalize_outreach_template_language,
    normalize_outreach_template_stage,
    render_bucket_followup_outreach_email,
    render_first_outreach_email_variant,
    render_outreach_email,
)
from app.video_shorts.services.trial_copy import DEFAULT_SHARE_TRIAL_DAYS, normalize_trial_days


SCHEDULED_OUTREACH_STATUSES_ACTIVE = {"scheduled", "processing"}
SCHEDULED_OUTREACH_MAX_ATTEMPTS = 3
SCHEDULED_OUTREACH_BACKOFF_MINUTES = 5
OUTREACH_RESEND_GUARD_MINUTES = 10
OUTREACH_ZOHO_FROM_EMAIL = "info@mintistudio.com"
OUTREACH_ZOHO_FROM_NAME = "Gokhan Saltik"
OUTREACH_GMAIL_HOST = "smtp.gmail.com"
OUTREACH_GMAIL_PORT = 465
OUTREACH_SEQUENCE_MAX_SENDS = 3
OUTREACH_SEQUENCE_BUSINESS_DAY_OFFSETS = {2: 3, 3: 4}
OUTREACH_PACIFIC_ZONE = ZoneInfo("America/Los_Angeles")
OUTREACH_BLOCKED_MONTH_DAYS = frozenset({(12, 24), (12, 25), (12, 31), (1, 1)})
OUTREACH_DAILY_NEW_CAP_DEFAULT = 8
OUTREACH_DAILY_TOTAL_CAP_DEFAULT = 40
OUTREACH_GMAIL_DAILY_CAP_DEFAULT = 3
OUTREACH_SEND_WINDOW_START_HOUR_PT = 7
OUTREACH_SEND_WINDOW_END_HOUR_PT = 16


def _positive_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(str(os.getenv(name, default)).strip()))
    except (TypeError, ValueError):
        return default


def outreach_daily_new_cap() -> int:
    return _positive_env_int("OUTREACH_DAILY_NEW_CAP", OUTREACH_DAILY_NEW_CAP_DEFAULT)


def outreach_daily_total_cap() -> int:
    return _positive_env_int("OUTREACH_DAILY_TOTAL_CAP", OUTREACH_DAILY_TOTAL_CAP_DEFAULT)


def outreach_sending_enabled() -> bool:
    value = str(os.getenv("OUTREACH_SENDING_ENABLED", "true") or "").strip().lower()
    return value not in {"0", "false", "no", "off", "paused"}


def is_outreach_send_day(value: date | datetime) -> bool:
    day = value.date() if isinstance(value, datetime) else value
    return day.weekday() < 5 and (day.month, day.day) not in OUTREACH_BLOCKED_MONTH_DAYS


def _pacific_day_bounds_utc(now: datetime | None = None) -> tuple[datetime, datetime]:
    now_utc = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    now_pacific = (now_utc or datetime.now(timezone.utc)).astimezone(OUTREACH_PACIFIC_ZONE)
    start_pacific = now_pacific.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_pacific.astimezone(timezone.utc), (start_pacific + timedelta(days=1)).astimezone(timezone.utc)


def load_outreach_daily_send_counts(conn, *, now: datetime | None = None) -> dict[str, int]:
    """Return scheduled-outreach sends for the current Pacific calendar day."""
    ensure_outreach_scheduled_email_schema(conn)
    day_start_utc, day_end_utc = _pacific_day_bounds_utc(now)
    row = conn.execute(
        """
        SELECT
          COUNT(*) FILTER (
            WHERE COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) = 1
          ),
          COUNT(*),
          COUNT(*) FILTER (
            WHERE COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) = 1
              AND COALESCE(NULLIF(s1_template, ''), 'standard') = 'shorts_poster'
          )
        FROM outreach_scheduled_emails
        WHERE status = 'sent'
          AND sent_at >= ?
          AND sent_at < ?
        """,
        [day_start_utc, day_end_utc],
    ).fetchone()
    return {
        "first": int((row[0] if row else 0) or 0),
        "total": int((row[1] if row else 0) or 0),
        "shorts_poster_first": int((row[2] if row else 0) or 0),
    }


def outreach_send_capacity(
    *,
    first_sent: int,
    total_sent: int,
    reserved_first: int,
    new_cap: int,
    total_cap: int,
) -> tuple[bool, bool]:
    """Return whether a first-touch and follow-up may be claimed, respectively."""
    del reserved_first
    effective_new_cap = min(max(0, new_cap), max(0, total_cap))
    first_available = total_sent < total_cap and first_sent < effective_new_cap
    # Due follow-ups use the shared total capacity first. New S1 messages may
    # still use any remaining capacity, up to their own daily cap.
    followup_available = total_sent < total_cap
    return first_available, followup_available


def normalize_outreach_recipient_email(value: object) -> str:
    return str(value or "").strip().lower()


def is_recipient_declined(conn, recipient_email: object) -> bool:
    normalized_email = normalize_outreach_recipient_email(recipient_email)
    if not normalized_email:
        return False
    share_link_columns = table_columns(conn, "short_share_links")
    if not {"recipient_email", "declined"}.issubset(share_link_columns):
        return False
    row = conn.execute(
        """
        SELECT 1
        FROM short_share_links
        WHERE lower(trim(coalesce(recipient_email, ''))) = ?
          AND COALESCE(declined, false) = true
        LIMIT 1
        """,
        [normalized_email],
    ).fetchone()
    return bool(row)


def load_share_link_recipient_email(conn, share_link_id: int) -> str:
    share_link_columns = table_columns(conn, "short_share_links")
    if "recipient_email" not in share_link_columns:
        return ""
    row = conn.execute(
        """
        SELECT recipient_email
        FROM short_share_links
        WHERE id = ?
        LIMIT 1
        """,
        [share_link_id],
    ).fetchone()
    return normalize_outreach_recipient_email(row[0] if row else "")


def _free_tool_url_for_lead(lead_id: object) -> str:
    clean_lead_id = str(lead_id or "").strip()
    query = urlencode(
        {
            "utm_source": "outreach",
            "utm_medium": "email",
            "utm_campaign": "followup",
            "lid": clean_lead_id,
        }
    )
    return f"https://mintistudio.com/tools/youtube-to-shorts?{query}"


def _outreach_utm_campaign(conn, *, lead_id: object, stage: object) -> str:
    clean_lead_id = str(lead_id or "").strip()
    if clean_lead_id:
        for table_name in ("outreach_niche_cohort", "discovery_leads"):
            columns = table_columns(conn, table_name)
            if not {"autopilot_lead_id", "niche_slug"}.issubset(columns):
                continue
            row = conn.execute(
                f"""
                SELECT niche_slug
                FROM {table_name}
                WHERE CAST(autopilot_lead_id AS VARCHAR) = ?
                  AND NULLIF(trim(COALESCE(niche_slug, '')), '') IS NOT NULL
                ORDER BY niche_slug ASC
                LIMIT 1
                """,
                [clean_lead_id],
            ).fetchone()
            if row and str(row[0] or "").strip():
                return str(row[0]).strip()
    normalized_stage = normalize_outreach_template_stage(stage)
    return f"outreach-{normalized_stage}"


def load_share_token_outreach_attribution(
    conn,
    *,
    share_link_id: object,
    lead_id: object,
) -> dict[str, object]:
    """Resolve canonical outreach attribution from the share token's database row."""
    clean_share_link_id = str(share_link_id or "").strip()
    clean_lead_id = str(lead_id or "").strip()
    sequence_number = 1
    stage = "first"
    schedule_id: int | None = None
    mailbox = ""
    if clean_share_link_id and table_columns(conn, "outreach_scheduled_emails"):
        row = conn.execute(
            """
            SELECT id,
                   COALESCE(sequence_number, CASE WHEN lower(stage) = 'first' THEN 1 ELSE 2 END),
                   stage
            FROM outreach_scheduled_emails
            WHERE CAST(share_link_id AS VARCHAR) = ?
              AND status IN ('sent', 'processing', 'scheduled', 'held')
            ORDER BY CASE status WHEN 'sent' THEN 0 WHEN 'processing' THEN 1 ELSE 2 END,
                     COALESCE(sent_at, scheduled_at, created_at) DESC NULLS LAST,
                     id DESC
            LIMIT 1
            """,
            [clean_share_link_id],
        ).fetchone()
        if row:
            schedule_id = int(row[0])
            sequence_number = _normalize_outreach_sequence_number(row[1], stage=row[2])
            stage = "first" if sequence_number == 1 else "followup"
    share_columns = table_columns(conn, "short_share_links") if clean_share_link_id else set()
    if clean_share_link_id and "outreach_sending_mailbox" in share_columns:
        row = conn.execute(
            "SELECT COALESCE(NULLIF(trim(outreach_sending_mailbox), ''), '') FROM short_share_links WHERE CAST(id AS VARCHAR) = ? LIMIT 1",
            [clean_share_link_id],
        ).fetchone()
        mailbox = str(row[0] or "").strip().lower() if row else ""
    attribution: dict[str, object] = {
        "utm_source": "outreach",
        "utm_medium": "email",
        "utm_campaign": _outreach_utm_campaign(conn, lead_id=clean_lead_id, stage=stage),
        "outreach_sequence_number": sequence_number,
        "outreach_step": f"S{sequence_number}",
        "outreach_stage": stage,
    }
    if clean_lead_id:
        attribution["autopilot_lead_id"] = clean_lead_id
    if schedule_id is not None:
        attribution["outreach_schedule_id"] = schedule_id
    if mailbox:
        attribution["outreach_sending_mailbox"] = mailbox
    return attribution


def _generated_count_for_share_link(conn, *, share_link_id: int, lead_id: object) -> int:
    """Return the same total count shown on the recipient watch page."""
    clean_lead_id = str(lead_id or "").strip()
    row = conn.execute(
        """
        SELECT
          CAST(sl.generated_video_id AS VARCHAR),
          NULLIF(CAST(sl.autopilot_lead_id AS VARCHAR), ''),
          CAST(gv.brand_id AS VARCHAR)
        FROM short_share_links sl
        LEFT JOIN shorts_generated_videos gv
          ON CAST(gv.id AS VARCHAR) = CAST(sl.generated_video_id AS VARCHAR)
        WHERE sl.id = ?
        LIMIT 1
        """,
        [share_link_id],
    ).fetchone()
    if not row:
        return 1
    generated_video_id = str(row[0] or "").strip()
    autopilot_lead_id = clean_lead_id or str(row[1] or "").strip()
    brand_id = str(row[2] or "").strip()
    if not generated_video_id or not autopilot_lead_id or not brand_id:
        return 1
    count_row = conn.execute(
        """
        SELECT COUNT(*)
        FROM shorts_generated_videos gv
        JOIN autopilot_leads l
          ON CAST(l.id AS VARCHAR) = ?
         AND CAST(l.user_id AS VARCHAR) = CAST(gv.user_id AS VARCHAR)
         AND CAST(l.brand_id AS VARCHAR) = CAST(gv.brand_id AS VARCHAR)
        WHERE CAST(gv.brand_id AS VARCHAR) = ?
          AND CAST(gv.id AS VARCHAR) <> ?
          AND NULLIF(trim(coalesce(gv.clip_filename, '')), '') IS NOT NULL
        """,
        [autopilot_lead_id, brand_id, generated_video_id],
    ).fetchone()
    additional_count = int((count_row or [0])[0] or 0)
    return max(1, additional_count + 1)


def load_share_link_discovery_signal(conn, autopilot_lead_id: object) -> dict[str, object]:
    lead_id = str(autopilot_lead_id or "").strip()
    if not lead_id:
        return {}
    discovery_columns = table_columns(conn, "discovery_leads")
    required_columns = {"autopilot_lead_id", "longform_last_60d", "shorts_last_15d"}
    if not required_columns.issubset(discovery_columns):
        return {}
    order_columns = []
    if "promoted_at" in discovery_columns:
        order_columns.append("promoted_at DESC")
    if "updated_at" in discovery_columns:
        order_columns.append("updated_at DESC")
    if "id" in discovery_columns:
        order_columns.append("id DESC")
    order_sql = ", ".join(order_columns) or "autopilot_lead_id"
    row = conn.execute(
        f"""
        SELECT longform_last_60d, shorts_last_15d
        FROM discovery_leads
        WHERE CAST(autopilot_lead_id AS VARCHAR) = ?
        ORDER BY {order_sql}
        LIMIT 1
        """,
        [lead_id],
    ).fetchone()
    if not row:
        return {}
    return {
        "longform_last_60d": row[0],
        "shorts_last_15d": row[1],
    }


def is_share_link_recipient_declined(
    conn,
    share_link_id: int,
    *,
    recipient_email_override: object = "",
) -> bool:
    recipient_email = normalize_outreach_recipient_email(recipient_email_override)
    if not recipient_email:
        recipient_email = load_share_link_recipient_email(conn, share_link_id)
    return is_recipient_declined(conn, recipient_email)


def ensure_outreach_scheduled_email_schema(conn) -> None:
    backend_name = getattr(conn, "backend_name", "")
    id_sql = "BIGSERIAL PRIMARY KEY" if backend_name == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    scheduled_at_sql = "TIMESTAMPTZ" if backend_name == "postgres" else "TIMESTAMP"
    timestamp_sql = "TIMESTAMPTZ" if backend_name == "postgres" else "TIMESTAMP"
    now_sql = "now()" if backend_name == "postgres" else "CURRENT_TIMESTAMP"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS outreach_scheduled_emails (
            id {id_sql},
            share_link_id BIGINT NOT NULL,
            stage VARCHAR NOT NULL,
            language VARCHAR NOT NULL,
            scheduled_at {scheduled_at_sql} NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'scheduled',
            sequence_number SMALLINT,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT {SCHEDULED_OUTREACH_MAX_ATTEMPTS},
            bucket_at_send VARCHAR,
            parent_send_id BIGINT,
            provider_message_id VARCHAR,
            error TEXT,
            sent_at {timestamp_sql},
            created_at {timestamp_sql} NOT NULL DEFAULT {now_sql},
            updated_at {timestamp_sql} NOT NULL DEFAULT {now_sql},
            created_by VARCHAR,
            s1_template VARCHAR NOT NULL DEFAULT 'standard',
            template_key VARCHAR,
            subject_id VARCHAR,
            variant_ids VARCHAR,
            rendered_subject TEXT,
            rendered_text TEXT,
            rendered_html TEXT,
            rendered_at {timestamp_sql}
        )
        """
    )
    cols = table_columns(conn, "outreach_scheduled_emails")
    for col_name, col_type in (
        ("share_link_id", "BIGINT"),
        ("stage", "VARCHAR"),
        ("language", "VARCHAR"),
        ("scheduled_at", scheduled_at_sql),
        ("status", "VARCHAR"),
        ("sequence_number", "SMALLINT"),
        ("attempts", "INTEGER DEFAULT 0"),
        ("max_attempts", f"INTEGER DEFAULT {SCHEDULED_OUTREACH_MAX_ATTEMPTS}"),
        ("bucket_at_send", "VARCHAR"),
        ("parent_send_id", "BIGINT"),
        ("recipient_email_override", "VARCHAR"),
        ("recipient_name_override", "VARCHAR"),
        ("provider_message_id", "VARCHAR"),
        ("error", "TEXT"),
        ("sent_at", timestamp_sql),
        ("created_at", timestamp_sql),
        ("updated_at", timestamp_sql),
        ("created_by", "VARCHAR"),
        ("held_reason", "VARCHAR"),
        ("held_at", timestamp_sql),
        ("held_by", "VARCHAR"),
        ("s1_template", "VARCHAR NOT NULL DEFAULT 'standard'"),
        ("template_key", "VARCHAR"),
        ("subject_id", "VARCHAR"),
        ("variant_ids", "VARCHAR"),
        ("rendered_subject", "TEXT"),
        ("rendered_text", "TEXT"),
        ("rendered_html", "TEXT"),
        ("rendered_at", timestamp_sql),
    ):
        if col_name in cols:
            continue
        conn.execute(f"ALTER TABLE outreach_scheduled_emails ADD COLUMN {col_name} {col_type}")
    try:
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_outreach_scheduled_due
            ON outreach_scheduled_emails(status, scheduled_at)
            """
        )
    except Exception:
        pass
    try:
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_outreach_scheduled_share_stage
            ON outreach_scheduled_emails(share_link_id, stage, status)
            """
        )
    except Exception:
        pass


def ensure_outreach_seed_send_schema(conn) -> None:
    backend_name = getattr(conn, "backend_name", "")
    id_sql = "BIGSERIAL PRIMARY KEY" if backend_name == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    timestamp_sql = "TIMESTAMPTZ" if backend_name == "postgres" else "TIMESTAMP"
    now_sql = "now()" if backend_name == "postgres" else "CURRENT_TIMESTAMP"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS outreach_seed_sends (
            id {id_sql},
            seed_date DATE NOT NULL,
            sending_mailbox VARCHAR NOT NULL,
            recipient_email VARCHAR NOT NULL,
            subject_id VARCHAR,
            variant_ids VARCHAR,
            provider_message_id VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'processing',
            error TEXT,
            sent_at {timestamp_sql},
            created_at {timestamp_sql} NOT NULL DEFAULT {now_sql},
            updated_at {timestamp_sql} NOT NULL DEFAULT {now_sql},
            UNIQUE(seed_date, sending_mailbox, recipient_email)
        )
        """
    )


def _share_public_url(token: str) -> str:
    base_url = (current_app.config.get("BASE_URL") or "https://mintistudio.com").rstrip("/")
    return f"{base_url}/w/{token}"


def resend_sender_domain_verified(sender_email: str) -> bool:
    sender_domain = str(sender_email or "").strip().lower().rsplit("@", 1)[-1]
    api_key = (os.getenv("RESEND_API_KEY") or "").strip()
    if not sender_domain or not api_key:
        return False
    try:
        response = requests.get(
            "https://api.resend.com/domains",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=8,
        )
        if response.status_code >= 400:
            current_app.logger.warning("Could not verify Resend sender domain %s: status=%s", sender_domain, response.status_code)
            return False
        payload = response.json()
    except Exception:
        current_app.logger.exception("Could not verify Resend sender domain %s", sender_domain)
        return False
    domains = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(domains, list):
        return False
    for domain in domains:
        if not isinstance(domain, dict):
            continue
        if str(domain.get("name") or "").strip().lower() != sender_domain:
            continue
        status = str(domain.get("status") or "").strip().lower()
        return status in {"verified", "success", "active"}
    return False


def _outreach_mailer() -> str:
    value = str(os.getenv("OUTREACH_MAILER") or "zoho").strip().lower()
    return value or "zoho"


def _outreach_postal_address() -> str:
    return str(os.getenv("OUTREACH_POSTAL_ADDRESS") or "").strip()


def _append_outreach_footer(*, text: str, html: str) -> tuple[str, str]:
    postal_address = _outreach_postal_address()
    brand_line = "Minti Studio" + (f" · {postal_address}" if postal_address else "")
    footer_text = (
        f'{brand_line}\n'
        'Not interested? Just reply "no" and I won\'t email you again.'
    )
    footer_html = (
        '<div style="margin-top:24px;color:#666;font-size:12px;line-height:1.5">'
        f'{escape(brand_line)}<br>'
        'Not interested? Just reply &quot;no&quot; and I won\'t email you again.'
        '</div>'
    )
    return f"{str(text or '').rstrip()}\n\n{footer_text}\n", f"{str(html or '').rstrip()}\n{footer_html}"


def _parse_gmail_warmup_start(value: object) -> date:
    clean_value = str(value or "").strip()
    for pattern in ("%Y-%m-%d", "%m-%d-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(clean_value, pattern).date()
        except ValueError:
            continue
    raise RuntimeError(f"Invalid Gmail warmup_start: {clean_value or '<empty>'}")


def outreach_gmail_accounts() -> list[dict[str, Any]]:
    raw_value = str(os.getenv("OUTREACH_GMAIL_ACCOUNTS") or "").strip()
    if not raw_value:
        return []
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise RuntimeError("OUTREACH_GMAIL_ACCOUNTS must be valid JSON") from exc
    if not isinstance(payload, list):
        raise RuntimeError("OUTREACH_GMAIL_ACCOUNTS must be a JSON list")
    accounts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            raise RuntimeError("Each Gmail outreach account must be an object")
        email = str(item.get("email") or "").strip().lower()
        password = "".join(str(item.get("app_password") or "").split())
        if not email or "@" not in email or not password:
            raise RuntimeError("Each Gmail outreach account requires email and app_password")
        if email in seen:
            raise RuntimeError(f"Duplicate Gmail outreach account: {email}")
        seen.add(email)
        accounts.append(
            {
                "email": email,
                "app_password": password,
                "warmup_start": _parse_gmail_warmup_start(item.get("warmup_start")),
            }
        )
    return accounts


def gmail_mailbox_daily_cap() -> int:
    return _positive_env_int("OUTREACH_GMAIL_DAILY_CAP", OUTREACH_GMAIL_DAILY_CAP_DEFAULT)


def _select_gmail_outreach_account(conn, *, now: datetime | None = None) -> dict[str, Any] | None:
    accounts = outreach_gmail_accounts()
    if not accounts:
        return None
    now_utc = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    day_start_utc, day_end_utc = _pacific_day_bounds_utc(now_utc)
    counts = {account["email"]: 0 for account in accounts}
    rows = conn.execute(
        """
        SELECT lower(trim(outreach_sending_mailbox)), COUNT(*)
        FROM short_share_links
        WHERE emailed_at >= ? AND emailed_at < ?
          AND NULLIF(trim(coalesce(outreach_sending_mailbox, '')), '') IS NOT NULL
        GROUP BY lower(trim(outreach_sending_mailbox))
        """,
        [day_start_utc, day_end_utc],
    ).fetchall()
    for row in rows:
        mailbox = str(row[0] or "").strip().lower()
        if mailbox in counts:
            counts[mailbox] = int(row[1] or 0)
    available = [
        account
        for account in accounts
        if counts[account["email"]] < gmail_mailbox_daily_cap()
    ]
    if not available:
        return None
    last_row = conn.execute(
        """
        SELECT lower(trim(outreach_sending_mailbox))
        FROM short_share_links
        WHERE NULLIF(trim(coalesce(outreach_sending_mailbox, '')), '') IS NOT NULL
        ORDER BY emailed_at DESC NULLS LAST, id DESC
        LIMIT 1
        """
    ).fetchone()
    last_mailbox = str(last_row[0] or "").strip().lower() if last_row else ""
    account_order = [account["email"] for account in accounts]
    start_index = (account_order.index(last_mailbox) + 1) % len(accounts) if last_mailbox in account_order else 0
    for offset in range(len(accounts)):
        candidate = accounts[(start_index + offset) % len(accounts)]
        if candidate in available:
            return candidate
    return available[0]


def _gmail_account_for_mailbox(mailbox: object) -> dict[str, Any]:
    normalized = str(mailbox or "").strip().lower()
    for account in outreach_gmail_accounts():
        if account["email"] == normalized:
            return account
    raise RuntimeError(f"Gmail outreach mailbox is not configured: {normalized or '<empty>'}")


def send_gmail_outreach_email(
    *,
    account: dict[str, Any],
    to_email: str,
    subject: str,
    html: str,
    text: str,
) -> dict[str, object]:
    recipient = str(to_email or "").strip()
    if not recipient or "@" not in recipient:
        raise RuntimeError("Outreach recipient email is missing")
    from_email = str(account["email"])
    message_id = make_msgid(domain=from_email.split("@", 1)[-1])
    message = EmailMessage(policy=policy.SMTP.clone(mangle_from_=False))
    message["From"] = formataddr((OUTREACH_ZOHO_FROM_NAME, from_email))
    message["To"] = recipient
    message["Reply-To"] = from_email
    message["Subject"] = str(subject or "").strip()
    message["Date"] = formatdate(localtime=False, usegmt=True)
    message["Message-ID"] = message_id
    message.set_content(str(text or ""))
    message.add_alternative(str(html or ""), subtype="html")
    raw_message = _serialize_zoho_message(message)
    with smtplib.SMTP_SSL(
        OUTREACH_GMAIL_HOST,
        OUTREACH_GMAIL_PORT,
        context=ssl.create_default_context(),
        timeout=20,
    ) as smtp:
        smtp.login(from_email, account["app_password"])
        refused = smtp.sendmail(from_email, [recipient], raw_message)
    if refused:
        raise RuntimeError(f"Gmail SMTP refused recipient: {refused}")
    return {
        "status_code": 250,
        "request_id": message_id,
        "message_id": message_id,
        "transport": "gmail",
    }


def _zoho_smtp_settings() -> dict[str, Any]:
    required = {
        "ZOHO_SMTP_HOST": str(os.getenv("ZOHO_SMTP_HOST") or "").strip(),
        "ZOHO_SMTP_PORT": str(os.getenv("ZOHO_SMTP_PORT") or "").strip(),
        "ZOHO_SMTP_USER": str(os.getenv("ZOHO_SMTP_USER") or "").strip(),
        "ZOHO_SMTP_PASS": str(os.getenv("ZOHO_SMTP_PASS") or "").strip(),
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise RuntimeError(f"Zoho SMTP env missing: {', '.join(missing)}")
    try:
        port = int(required["ZOHO_SMTP_PORT"])
    except ValueError as exc:
        raise RuntimeError("ZOHO_SMTP_PORT must be an integer") from exc
    user = required["ZOHO_SMTP_USER"].lower()
    if user != OUTREACH_ZOHO_FROM_EMAIL:
        raise RuntimeError("ZOHO_SMTP_USER must be info@mintistudio.com for Zoho outreach")
    return {
        "host": required["ZOHO_SMTP_HOST"],
        "port": port,
        "user": required["ZOHO_SMTP_USER"],
        "password": required["ZOHO_SMTP_PASS"],
    }


def send_zoho_outreach_email(
    *,
    to_email: str,
    subject: str,
    html: str,
    text: str,
) -> dict[str, object]:
    recipient = str(to_email or "").strip()
    if not recipient or "@" not in recipient:
        raise RuntimeError("Outreach recipient email is missing")
    return send_zoho_email(
        to_email=recipient,
        subject=subject,
        text=text,
        html=html,
    )


def _build_zoho_message(
    *,
    to_email: str,
    subject: str,
    text: str,
    html: str | None = None,
    extra_headers: dict[str, str] | None = None,
    from_name: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> tuple[EmailMessage, str, str]:
    recipient = str(to_email or "").strip()
    if not recipient or "@" not in recipient:
        raise RuntimeError("Email recipient is missing")
    message_id = make_msgid(domain="mintistudio.com")
    message = EmailMessage(policy=policy.SMTP.clone(mangle_from_=False))
    message["From"] = formataddr((from_name or OUTREACH_ZOHO_FROM_NAME, OUTREACH_ZOHO_FROM_EMAIL))
    message["To"] = recipient
    message["Reply-To"] = OUTREACH_ZOHO_FROM_EMAIL
    message["Subject"] = str(subject or "").strip()
    message["Date"] = formatdate(localtime=False, usegmt=True)
    message["Message-ID"] = message_id
    for header_name, header_value in (extra_headers or {}).items():
        normalized_name = str(header_name or "").strip()
        if not normalized_name or normalized_name.lower() in {
            "from",
            "to",
            "reply-to",
            "subject",
            "date",
            "message-id",
        }:
            continue
        message[normalized_name] = str(header_value or "").strip()
    message.set_content(str(text or ""))
    if html is not None:
        message.add_alternative(str(html), subtype="html")
    for attachment in attachments or []:
        filename = str(attachment.get("filename") or "attachment").strip() or "attachment"
        content_type = str(attachment.get("content_type") or "application/octet-stream").strip().lower()
        maintype, separator, subtype = content_type.partition("/")
        if not separator or not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        data = attachment.get("data")
        if not isinstance(data, (bytes, bytearray)):
            raise RuntimeError(f"Email attachment {filename} is not binary data")
        message.add_attachment(bytes(data), maintype=maintype, subtype=subtype, filename=filename)
    return message, recipient, message_id


def _serialize_zoho_message(message: EmailMessage) -> bytes:
    output = BytesIO()
    generator = BytesGenerator(output, policy=message.policy, mangle_from_=False)
    generator.flatten(message)
    return output.getvalue()


def send_zoho_email(
    *,
    to_email: str,
    subject: str,
    text: str,
    html: str | None = None,
    extra_headers: dict[str, str] | None = None,
    from_name: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, object]:
    settings = _zoho_smtp_settings()
    message, recipient, message_id = _build_zoho_message(
        to_email=to_email,
        subject=subject,
        text=text,
        html=html,
        extra_headers=extra_headers,
        from_name=from_name,
        attachments=attachments,
    )
    raw_message = _serialize_zoho_message(message)

    context = ssl.create_default_context()
    if int(settings["port"]) == 465:
        with smtplib.SMTP_SSL(settings["host"], settings["port"], context=context, timeout=20) as smtp:
            smtp.login(settings["user"], settings["password"])
            refused = smtp.sendmail(OUTREACH_ZOHO_FROM_EMAIL, [recipient], raw_message)
    else:
        with smtplib.SMTP(settings["host"], settings["port"], timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(settings["user"], settings["password"])
            refused = smtp.sendmail(OUTREACH_ZOHO_FROM_EMAIL, [recipient], raw_message)
    if refused:
        raise RuntimeError(f"Zoho SMTP refused recipient: {refused}")
    return {
        "status_code": 250,
        "request_id": message_id,
        "message_id": message_id,
        "transport": "zoho",
    }


def render_share_link_outreach_email(
    conn,
    share_link_id: int,
    *,
    stage: object,
    language: object,
    sequence_number: object = None,
    s1_template_override: object = None,
    variant_ids_override: object = None,
) -> dict[str, Any]:
    normalized_stage = normalize_outreach_template_stage(stage)
    normalized_language = normalize_outreach_template_language(language)
    normalized_sequence = _normalize_outreach_sequence_number(sequence_number, stage=normalized_stage)
    row = conn.execute(
        """
        SELECT
          sl.id,
          sl.token,
          CASE
            WHEN NULLIF(CAST(sl.autopilot_lead_id AS VARCHAR), '') IS NOT NULL
            THEN COALESCE(NULLIF(l.recipient_name, ''), NULLIF(l.creator_name, ''), sl.recipient_name)
            ELSE sl.recipient_name
          END AS effective_recipient_name,
          sl.recipient_email,
          sl.language,
          COALESCE(sl.trial_days, ?) AS trial_days,
          sl.emailed_at,
          sl.first_email_template_key,
          sl.followup_sent,
          sl.followup_sent_at,
          sl.followup_template_key,
          COALESCE(NULLIF(yv.title, ''), NULLIF(gv.source_video_id, '')) AS source_video_title,
          COALESCE(sl.archived, false) AS archived,
          sl.autopilot_lead_id,
          COALESCE(NULLIF(l.creator_name, ''), NULLIF(sl.recipient_name, '')) AS channel_name,
          NULLIF(trim(sl.outreach_sending_mailbox), '') AS outreach_sending_mailbox,
          COALESCE(NULLIF(gv.generated_title, ''), NULLIF(gv.clip_filename, ''), 'Your Short') AS short_title,
          NULLIF(trim(sl.outreach_subject_id), '') AS outreach_subject_id,
          NULLIF(trim(sl.outreach_variant_ids), '') AS outreach_variant_ids,
          COALESCE(NULLIF(trim(sl.s1_template), ''), 'standard') AS s1_template,
          sl.s1_shorts_15d
        FROM short_share_links sl
        LEFT JOIN autopilot_leads l
          ON NULLIF(CAST(sl.autopilot_lead_id AS VARCHAR), '') IS NOT NULL
         AND CAST(l.id AS VARCHAR) = CAST(sl.autopilot_lead_id AS VARCHAR)
        LEFT JOIN shorts_generated_videos gv
          ON CAST(gv.id AS VARCHAR) = CAST(sl.generated_video_id AS VARCHAR)
        LEFT JOIN youtube_videos yv
          ON CAST(yv.video_id AS VARCHAR) = CAST(gv.source_video_id AS VARCHAR)
        WHERE sl.id = ?
        LIMIT 1
        """,
        [DEFAULT_SHARE_TRIAL_DAYS, share_link_id],
    ).fetchone()
    if not row:
        raise LookupError("not_found")
    token = str(row[1] or "").strip()
    if not token:
        raise ValueError("missing_share_token")
    recipient_email = str(row[3] or "").strip()
    if not recipient_email or "@" not in recipient_email:
        raise ValueError("missing_recipient_email")
    if bool(row[12]):
        raise ValueError("share_link_archived")
    if is_recipient_declined(conn, recipient_email):
        raise ValueError("recipient_declined")
    share_url = _share_public_url(token)
    trial_days = normalize_trial_days(row[5], default=DEFAULT_SHARE_TRIAL_DAYS)
    recipient_name = str(row[2] or "").strip()
    source_video_title = str(row[11] or "").strip()
    lead_id = str(row[13] or "").strip()
    utm_campaign = _outreach_utm_campaign(
        conn,
        lead_id=lead_id,
        stage=normalized_stage,
    )
    channel_name = str(row[14] or "").strip()
    short_title = str(row[16] or "").strip() or "Your Short"
    generated_count = _generated_count_for_share_link(conn, share_link_id=share_link_id, lead_id=lead_id)
    free_tool_url = _free_tool_url_for_lead(lead_id)
    discovery_signal = load_share_link_discovery_signal(conn, row[13])
    effective_s1_template = normalize_s1_template(
        s1_template_override if s1_template_override is not None else row[19]
    )
    effective_variant_ids = variant_ids_override if variant_ids_override is not None else row[18]
    rendered_email = render_outreach_email(
        stage=normalized_stage,
        language=normalized_language,
        recipient_name=recipient_name,
        share_url=share_url,
        trial_days=trial_days,
        video_title=source_video_title,
        longform_last_60d=discovery_signal.get("longform_last_60d"),
        shorts_last_15d=(
            row[20]
            if effective_s1_template == "shorts_poster"
            else discovery_signal.get("shorts_last_15d")
        ),
        generated_count=generated_count,
        free_tool_url=free_tool_url,
        channel_name=channel_name,
        short_title=short_title,
        postal_address=_outreach_postal_address(),
        variant_ids=effective_variant_ids,
        s1_template=effective_s1_template,
        s1_subject_id=row[17],
        sequence_number=normalized_sequence,
        utm_campaign=utm_campaign,
    )
    if not (normalized_stage == "first" and normalized_language == "EN"):
        rendered_text, rendered_html = _append_outreach_footer(
            text=rendered_email["text"],
            html=rendered_email["html"],
        )
        rendered_email = {**rendered_email, "text": rendered_text, "html": rendered_html}
    clipboard_text = f"Subject: {rendered_email['subject']}\n\n{rendered_email['text']}"
    return {
        "row": row,
        "recipient_email": recipient_email,
        "recipient_name": recipient_name,
        "share_url": share_url,
        "trial_days": trial_days,
        "video_title": source_video_title,
        "lead_id": lead_id,
        "generated_count": generated_count,
        "free_tool_url": free_tool_url,
        "channel_name": channel_name,
        "short_title": short_title,
        "discovery_signal": discovery_signal,
        "email": rendered_email,
        "clipboard_text": clipboard_text,
        "emailed_at": row[6],
        "first_email_template_key": str(row[7] or "").strip(),
        "followup_sent_at": row[9],
        "followup_template_key": str(row[10] or "").strip(),
        "outreach_sending_mailbox": str(row[15] or "").strip().lower(),
        "outreach_subject_id": str(row[17] or "").strip().upper(),
        "outreach_variant_ids": str(row[18] or "").strip().upper(),
        "s1_template": effective_s1_template,
        "s1_shorts_15d": int(row[20]) if row[20] is not None else None,
        "sequence_number": normalized_sequence,
        "utm_campaign": utm_campaign,
    }


def _normalize_outreach_sequence_number(value: object, *, stage: object = "first") -> int:
    try:
        sequence_number = int(value or 0)
    except (TypeError, ValueError):
        sequence_number = 0
    if sequence_number <= 0:
        sequence_number = 1 if normalize_outreach_template_stage(stage) == "first" else 2
    return max(1, min(OUTREACH_SEQUENCE_MAX_SENDS, sequence_number))


def _scheduled_outreach_render_row(conn, schedule_id: int) -> Any:
    return conn.execute(
        """
        SELECT id, share_link_id, stage, language,
               COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END),
               COALESCE(NULLIF(s1_template, ''), 'standard'),
               template_key, subject_id, variant_ids,
               rendered_subject, rendered_text, rendered_html
        FROM outreach_scheduled_emails
        WHERE id = ?
        LIMIT 1
        """,
        [schedule_id],
    ).fetchone()


def materialize_scheduled_outreach_render(
    conn,
    *,
    schedule_id: int,
    force: bool = False,
) -> dict[str, Any]:
    """Freeze one scheduled email's complete render before it can be sent."""
    ensure_outreach_scheduled_email_schema(conn)
    row = _scheduled_outreach_render_row(conn, schedule_id)
    if not row:
        raise LookupError("scheduled_email_not_found")
    sequence_number = _normalize_outreach_sequence_number(row[4], stage=row[2])
    share_template_row = conn.execute(
        "SELECT COALESCE(NULLIF(trim(s1_template), ''), 'standard') FROM short_share_links WHERE id = ? LIMIT 1",
        [int(row[1])],
    ).fetchone()
    render_s1_template = normalize_s1_template(
        row[5] if force else (share_template_row[0] if share_template_row else row[5])
    )
    rendered = render_share_link_outreach_email(
        conn,
        int(row[1]),
        stage=row[2],
        language=row[3],
        sequence_number=sequence_number,
        s1_template_override=render_s1_template,
        variant_ids_override=row[8],
    )
    stored_complete = all(str(value or "").strip() for value in (row[9], row[10], row[11]))
    if stored_complete and not force:
        rendered["email"] = {
            **rendered["email"],
            "key": str(row[6] or rendered["email"].get("key") or ""),
            "subject_id": str(row[7] or ""),
            "variant_ids": str(row[8] or ""),
            "subject": str(row[9]),
            "text": str(row[10]),
            "html": str(row[11]),
        }
        rendered["clipboard_text"] = f"Subject: {row[9]}\n\n{row[10]}"
        return rendered

    rendered_email = rendered["email"]
    resolved_template = render_s1_template
    if sequence_number == 1 and rendered_email.get("key") != "SHORTS_POSTER_EN":
        resolved_template = S1_TEMPLATE_STANDARD
    subject_id = str(row[7] or "") if force else str(rendered_email.get("subject_id") or "")
    variant_ids = str(row[8] or "") if force else str(rendered_email.get("variant_ids") or "")
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET s1_template = ?, template_key = ?, subject_id = ?, variant_ids = ?,
               rendered_subject = ?, rendered_text = ?, rendered_html = ?,
               rendered_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
         WHERE id = ?
        """,
        [
            resolved_template,
            str(rendered_email.get("key") or "") or None,
            subject_id or None,
            variant_ids or None,
            str(rendered_email.get("subject") or ""),
            str(rendered_email.get("text") or ""),
            str(rendered_email.get("html") or ""),
            schedule_id,
        ],
    )
    if sequence_number == 1:
        conn.execute(
            """
            UPDATE short_share_links
               SET s1_template = ?, outreach_subject_id = ?, outreach_variant_ids = ?
             WHERE id = ?
            """,
            [resolved_template, subject_id or None, variant_ids or None, int(row[1])],
        )
    rendered["s1_template"] = resolved_template
    return rendered


def load_frozen_scheduled_outreach_render(
    conn,
    *,
    share_link_id: int,
    sequence_number: object,
) -> dict[str, Any] | None:
    """Load the newest complete stored render for an admin preview without writing."""
    normalized_sequence = _normalize_outreach_sequence_number(sequence_number)
    row = conn.execute(
        """
        SELECT id
        FROM outreach_scheduled_emails
        WHERE share_link_id = ?
          AND COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) = ?
          AND rendered_subject IS NOT NULL
          AND rendered_text IS NOT NULL
          AND rendered_html IS NOT NULL
        ORDER BY
          CASE WHEN status IN ('scheduled', 'processing') THEN 0
               WHEN status = 'sent' THEN 1 ELSE 2 END,
          id DESC
        LIMIT 1
        """,
        [share_link_id, normalized_sequence],
    ).fetchone()
    if not row:
        return None
    frozen = _scheduled_outreach_render_row(conn, int(row[0]))
    if not frozen:
        return None
    rendered = render_share_link_outreach_email(
        conn,
        share_link_id,
        stage=frozen[2],
        language=frozen[3],
        sequence_number=frozen[4],
        s1_template_override=frozen[5],
        variant_ids_override=frozen[8],
    )
    rendered["email"] = {
        **rendered["email"],
        "key": str(frozen[6] or rendered["email"].get("key") or ""),
        "subject_id": str(frozen[7] or ""),
        "variant_ids": str(frozen[8] or ""),
        "subject": str(frozen[9]),
        "text": str(frozen[10]),
        "html": str(frozen[11]),
    }
    rendered["clipboard_text"] = f"Subject: {frozen[9]}\n\n{frozen[10]}"
    rendered["schedule_id"] = int(frozen[0])
    return rendered


def _as_utc(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def send_share_link_outreach_email(
    conn,
    *,
    share_link_id: int,
    stage: object,
    language: object,
    confirm_resend: bool = False,
    recipient_email_override: str = "",
    sequence_number: object = None,
    bucket_at_send: str = "",
    sending_mailbox_override: str = "",
    schedule_id: int | None = None,
) -> dict[str, Any]:
    if not outreach_sending_enabled():
        return {"ok": False, "error": "outreach_sending_paused"}
    normalized_stage = normalize_outreach_template_stage(stage)
    normalized_sequence = _normalize_outreach_sequence_number(sequence_number, stage=normalized_stage)
    if schedule_id is not None:
        rendered = materialize_scheduled_outreach_render(conn, schedule_id=schedule_id)
    else:
        rendered = render_share_link_outreach_email(
            conn,
            share_link_id,
            stage=normalized_stage,
            language=language,
            sequence_number=normalized_sequence,
        )
    rendered_email = rendered["email"]
    template_key = rendered_email["key"]
    override_to_email = str(recipient_email_override or "").strip()
    previous_sent_at = rendered["followup_sent_at"] if normalized_stage == "followup" else rendered["emailed_at"]
    previous_template_key = rendered["followup_template_key"] if normalized_stage == "followup" else rendered["first_email_template_key"]
    sent_at_utc = _as_utc(previous_sent_at)
    if (
        not override_to_email
        and
        sent_at_utc
        and previous_template_key == template_key
        and not confirm_resend
        and sent_at_utc >= (datetime.now(timezone.utc) - timedelta(minutes=OUTREACH_RESEND_GUARD_MINUTES))
    ):
        return {
            "ok": False,
            "error": "recently_sent",
            "requires_confirmation": True,
            "sent_at": previous_sent_at,
            "template_key": template_key,
        }

    mailer = _outreach_mailer()
    recipient_email = override_to_email or rendered["recipient_email"]
    rendered_text, rendered_html = rendered_email["text"], rendered_email["html"]
    persisted_mailbox = str(rendered.get("outreach_sending_mailbox") or "").strip().lower()
    forced_mailbox = str(sending_mailbox_override or "").strip().lower()
    effective_mailer = mailer
    selected_gmail_account: dict[str, Any] | None = None
    limits = outreach_limits.settings(conn)
    if limits:
        outreach_limits.lock(conn)
        limits = outreach_limits.settings(conn)
        usage = next(iter(outreach_limits.history(conn, reserve=True).values()))
        followup = normalized_stage == "followup"
        if schedule_id:
            forced_mailbox = conn.execute(
                "SELECT sender_address FROM outreach_scheduled_emails WHERE id=?", [schedule_id]
            ).fetchone()[0]
            if forced_mailbox in usage:
                usage[forced_mailbox][int(followup)] -= 1
        choices = outreach_limits.available(limits, usage, followup)
        if followup:
            forced_mailbox = persisted_mailbox
        elif not forced_mailbox and choices:
            forced_mailbox = min(choices, key=lambda a: usage[a][0] / limits[a][1])
        if forced_mailbox not in choices:
            return {"ok": False, "error": "mailbox_full"}
    if limits and not outreach_sending_enabled():
        return {"ok": False, "error": "outreach_sending_paused"}
    if normalized_stage == "followup" and persisted_mailbox:
        if persisted_mailbox == OUTREACH_ZOHO_FROM_EMAIL:
            effective_mailer = "zoho"
        elif persisted_mailbox == "hello@mintistudio.com":
            effective_mailer = "resend"
        else:
            effective_mailer = "gmail"
    if forced_mailbox:
        effective_mailer = "zoho" if forced_mailbox == OUTREACH_ZOHO_FROM_EMAIL else "gmail"
    elif normalized_stage == "first" and not persisted_mailbox and mailer != "resend":
        selected_gmail_account = _select_gmail_outreach_account(conn)
        effective_mailer = "gmail" if selected_gmail_account else "zoho"

    selected_mailbox = persisted_mailbox
    if effective_mailer == "zoho":
        send_result = send_zoho_outreach_email(
            to_email=recipient_email,
            subject=rendered_email["subject"],
            html=rendered_html,
            text=rendered_text,
        )
        requested_from_email = OUTREACH_ZOHO_FROM_EMAIL
        selected_mailbox = requested_from_email
        verified_sender = True
    elif effective_mailer == "gmail":
        account = (
            _gmail_account_for_mailbox(forced_mailbox or persisted_mailbox)
            if (forced_mailbox or persisted_mailbox)
            else selected_gmail_account or _select_gmail_outreach_account(conn)
        )
        if account is None:
            raise RuntimeError("No Gmail outreach mailbox has available capacity")
        send_result = send_gmail_outreach_email(
            account=account,
            to_email=recipient_email,
            subject=rendered_email["subject"],
            html=rendered_html,
            text=rendered_text,
        )
        requested_from_email = str(account["email"])
        selected_mailbox = requested_from_email
        verified_sender = True
    elif effective_mailer == "resend":
        requested_from_email = "hello@mintistudio.com"
        selected_mailbox = requested_from_email
        verified_sender = resend_sender_domain_verified(requested_from_email)
        outreach_from_email = requested_from_email if verified_sender else ""
        send_result = send_resend_email(
            to_email=recipient_email,
            subject=rendered_email["subject"],
            html=rendered_html,
            text=rendered_text,
            from_display_name="Gokhan Saltik",
            from_email=outreach_from_email,
            reply_to_email="hello@mintistudio.com",
            error_message="Outreach email could not be sent.",
        )
    else:
        raise RuntimeError(f"Unsupported OUTREACH_MAILER: {effective_mailer}")
    if limits and not schedule_id:
        conn.execute("INSERT INTO outreach_manual_usage (sender_address, stage) VALUES (?,?)", [selected_mailbox, normalized_stage])
    provider_message_id = str(send_result.get("request_id") or "").strip()
    if override_to_email:
        return {
            "ok": True,
            "stage": normalized_stage,
            "language": rendered_email["language"],
            "template_key": template_key,
            "provider_message_id": provider_message_id,
            "from_email": requested_from_email if verified_sender else os.getenv("MAIL_FROM", ""),
            "info_sender_verified": verified_sender,
            "recipient_email_override": override_to_email,
            "transport": effective_mailer,
            "subject_id": str(rendered_email.get("subject_id") or ""),
            "variant_ids": str(rendered_email.get("variant_ids") or ""),
        }
    if normalized_stage == "followup":
        conn.execute(
            """
            UPDATE short_share_links
               SET followup_sent = TRUE,
                   followup_sent_at = CURRENT_TIMESTAMP,
                   followup_provider_message_id = ?,
                   followup_template_key = ?
             WHERE id = ?
            """,
            [provider_message_id or None, template_key, share_link_id],
        )
    else:
        conn.execute(
            """
            UPDATE short_share_links
               SET emailed_at = COALESCE(emailed_at, CURRENT_TIMESTAMP),
                   first_email_provider_message_id = ?,
                   first_email_template_key = ?,
                   outreach_sending_mailbox = COALESCE(NULLIF(outreach_sending_mailbox, ''), ?),
                   outreach_subject_id = ?,
                   outreach_variant_ids = ?
             WHERE id = ?
            """,
            [
                provider_message_id or None,
                template_key,
                selected_mailbox or None,
                str(rendered_email.get("subject_id") or "") or None,
                str(rendered_email.get("variant_ids") or "") or None,
                share_link_id,
            ],
        )
    lead_id = str(rendered["row"][13] or "").strip()
    if lead_id:
        record_lead_pipeline_event(
            conn,
            lead_id=lead_id,
            event_type="email_sent",
            to_state="sent",
            detail={
                "share_link_id": share_link_id,
                "stage": normalized_stage,
                "sequence_number": normalized_sequence,
                "bucket_at_send": bucket_at_send,
                "language": rendered_email["language"],
                "template_key": template_key,
                "provider_message_id": provider_message_id,
                "subject_id": str(rendered_email.get("subject_id") or ""),
                "variant_ids": str(rendered_email.get("variant_ids") or ""),
            },
        )
    return {
        "ok": True,
        "stage": normalized_stage,
        "sequence_number": normalized_sequence,
        "bucket_at_send": bucket_at_send,
        "language": rendered_email["language"],
        "template_key": template_key,
        "provider_message_id": provider_message_id,
        "from_email": requested_from_email if verified_sender else os.getenv("MAIL_FROM", ""),
        "info_sender_verified": verified_sender,
        "transport": effective_mailer,
        "subject_id": str(rendered_email.get("subject_id") or ""),
        "variant_ids": str(rendered_email.get("variant_ids") or ""),
    }


def schedule_outreach_email(
    conn,
    *,
    share_link_id: int,
    stage: object,
    language: object,
    scheduled_at: datetime,
    created_by: str = "",
    sequence_number: object = None,
    parent_send_id: object = None,
) -> dict[str, Any]:
    ensure_outreach_scheduled_email_schema(conn)
    if is_share_link_recipient_declined(conn, share_link_id):
        raise ValueError("recipient_declined")
    normalized_stage = normalize_outreach_template_stage(stage)
    normalized_language = normalize_outreach_template_language(language)
    normalized_sequence = _normalize_outreach_sequence_number(sequence_number, stage=normalized_stage)
    share_row = conn.execute(
        "SELECT COALESCE(NULLIF(trim(s1_template), ''), 'standard') FROM short_share_links WHERE id = ? LIMIT 1",
        [share_link_id],
    ).fetchone()
    s1_template = normalize_s1_template(share_row[0] if share_row else None)
    try:
        normalized_parent_send_id = int(parent_send_id) if parent_send_id is not None else None
    except (TypeError, ValueError):
        normalized_parent_send_id = None
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'cancelled',
               error = 'replaced_by_new_schedule',
               updated_at = CURRENT_TIMESTAMP
         WHERE share_link_id = ?
           AND stage = ?
           AND COALESCE(sequence_number, ?) = ?
           AND status IN ('scheduled', 'processing')
        """,
        [share_link_id, normalized_stage, normalized_sequence, normalized_sequence],
    )
    conn.execute(
        """
        INSERT INTO outreach_scheduled_emails (
            share_link_id,
            stage,
            language,
            scheduled_at,
            status,
            sequence_number,
            attempts,
            max_attempts,
            parent_send_id,
            created_by,
            s1_template,
            created_at,
            updated_at
        )
        VALUES (?, ?, ?, ?, 'scheduled', ?, 0, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        [
            share_link_id,
            normalized_stage,
            normalized_language,
            scheduled_at,
            normalized_sequence,
            SCHEDULED_OUTREACH_MAX_ATTEMPTS,
            normalized_parent_send_id,
            created_by or None,
            s1_template,
        ],
    )
    row = conn.execute(
        """
        SELECT id, share_link_id, stage, language, scheduled_at, status, sequence_number, parent_send_id
        FROM outreach_scheduled_emails
        WHERE share_link_id = ? AND stage = ? AND COALESCE(sequence_number, ?) = ? AND status = 'scheduled'
        ORDER BY id DESC
        LIMIT 1
        """,
        [share_link_id, normalized_stage, normalized_sequence, normalized_sequence],
    ).fetchone()
    frozen = materialize_scheduled_outreach_render(conn, schedule_id=int(row[0]))
    return {
        "id": int(row[0]),
        "share_link_id": int(row[1]),
        "stage": str(row[2] or ""),
        "language": str(row[3] or ""),
        "scheduled_at": row[4],
        "status": str(row[5] or ""),
        "sequence_number": int(row[6] or normalized_sequence),
        "parent_send_id": int(row[7]) if row[7] is not None else None,
        "s1_template": frozen["s1_template"],
        "subject_id": str(frozen["email"].get("subject_id") or ""),
        "variant_ids": str(frozen["email"].get("variant_ids") or ""),
        "subject": str(frozen["email"].get("subject") or ""),
        "text": str(frozen["email"].get("text") or ""),
    }


def cancel_scheduled_outreach_email(conn, *, schedule_id: int, share_link_id: int) -> bool:
    ensure_outreach_scheduled_email_schema(conn)
    updated = conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'cancelled',
               updated_at = CURRENT_TIMESTAMP
         WHERE id = ?
           AND share_link_id = ?
           AND status = 'scheduled'
        """,
        [schedule_id, share_link_id],
    )
    return getattr(updated, "rowcount", 0) > 0


def claim_due_scheduled_outreach_email(conn) -> dict[str, Any] | None:
    if not outreach_sending_enabled():
        return None
    ensure_outreach_scheduled_email_schema(conn)
    now_utc = datetime.now(timezone.utc)
    if not is_outreach_send_day(now_utc.astimezone(OUTREACH_PACIFIC_ZONE)):
        return None
    limits = outreach_limits.settings(conn)
    if limits:
        outreach_limits.lock(conn)
        limits = outreach_limits.settings(conn)
        usage = next(iter(outreach_limits.history(conn, now_utc, reserve=True).values()))
        new_boxes = outreach_limits.available(limits, usage, False)
        fu_boxes = outreach_limits.available(limits, usage, True)
        if not new_boxes and not fu_boxes:
            return None
        first_capacity_available = bool(new_boxes)
        followup_capacity_available = bool(fu_boxes)
        poster_available = True
    else:
        counts = load_outreach_daily_send_counts(conn, now=now_utc)
        first_capacity_available, followup_capacity_available = outreach_send_capacity(
            first_sent=counts["first"], total_sent=counts["total"], reserved_first=0,
            new_cap=outreach_daily_new_cap(), total_cap=outreach_daily_total_cap(),
        )
        poster_available = counts["shorts_poster_first"] < 5
    if not first_capacity_available and not followup_capacity_available:
        return None
    stage_filter_sql = """
      AND (
        (COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) = 1
         AND ?
         AND (COALESCE(NULLIF(s1_template, ''), 'standard') <> 'shorts_poster' OR ?))
        OR
        (COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) >= 2 AND ?)
      )
    """
    stage_filter_params = [first_capacity_available, poster_available, followup_capacity_available]
    if limits:
        stage_filter_sql += f"""
            AND (stage='first' OR share_link_id IN (
                {outreach_limits.followup_links(fu_boxes)}
            ))
        """
        stage_filter_params.extend(fu_boxes)
    if getattr(conn, "backend_name", "") == "postgres":
        row = conn.execute(
            f"""
            UPDATE outreach_scheduled_emails
               SET status = 'processing',
                   updated_at = now()
             WHERE id = (
                 SELECT id
                 FROM outreach_scheduled_emails
                 WHERE status = 'scheduled'
                   AND scheduled_at <= now()
                   {stage_filter_sql}
                 ORDER BY
                   CASE WHEN COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) >= 2
                        THEN 0 ELSE 1 END,
                   scheduled_at ASC,
                   id ASC
                 FOR UPDATE SKIP LOCKED
                 LIMIT 1
             )
             RETURNING id, share_link_id, stage, language, attempts, max_attempts,
                       recipient_email_override, recipient_name_override,
                       sequence_number, parent_send_id
            """,
            stage_filter_params,
        ).fetchone()
    else:
        row = conn.execute(
            f"""
            SELECT id, share_link_id, stage, language, attempts, max_attempts,
                   recipient_email_override, recipient_name_override,
                   sequence_number, parent_send_id
            FROM outreach_scheduled_emails
            WHERE status = 'scheduled'
              AND scheduled_at <= CURRENT_TIMESTAMP
              {stage_filter_sql}
            ORDER BY
              CASE WHEN COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) >= 2
                   THEN 0 ELSE 1 END,
              scheduled_at ASC,
              id ASC
            LIMIT 1
            """,
            stage_filter_params,
        ).fetchone()
        if row:
            conn.execute(
                """
                UPDATE outreach_scheduled_emails
                   SET status = 'processing',
                       updated_at = CURRENT_TIMESTAMP
                 WHERE id = ?
                   AND status = 'scheduled'
                """,
                [row[0]],
            )
    if not row:
        return None
    if limits:
        if row[2] == 'first':
            address = min(new_boxes, key=lambda a: usage[a][0] / limits[a][1])
        else:
            address = conn.execute("SELECT lower(trim(outreach_sending_mailbox)) FROM short_share_links WHERE id=?", [row[1]]).fetchone()[0]
        conn.execute("UPDATE outreach_scheduled_emails SET sender_address=? WHERE id=?", [address, row[0]])
    conn.commit()
    return {
        "id": int(row[0]),
        "share_link_id": int(row[1]),
        "stage": str(row[2] or "first"),
        "language": str(row[3] or "EN"),
        "attempts": int(row[4] or 0),
        "max_attempts": int(row[5] or SCHEDULED_OUTREACH_MAX_ATTEMPTS),
        "recipient_email_override": str(row[6] or "").strip() if len(row) > 6 else "",
        "recipient_name_override": str(row[7] or "").strip() if len(row) > 7 else "",
        "sequence_number": _normalize_outreach_sequence_number(row[8] if len(row) > 8 else None, stage=row[2]),
        "parent_send_id": int(row[9]) if len(row) > 9 and row[9] is not None else None,
    }


def mark_scheduled_outreach_sent(
    conn,
    *,
    schedule_id: int,
    provider_message_id: str = "",
    bucket_at_send: str = "",
    sequence_number: object = None,
) -> None:
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'sent',
               provider_message_id = ?,
               bucket_at_send = ?,
               sequence_number = COALESCE(?, sequence_number),
               sent_at = CURRENT_TIMESTAMP,
               updated_at = CURRENT_TIMESTAMP,
               error = NULL
         WHERE id = ?
        """,
        [provider_message_id or None, bucket_at_send or None, sequence_number, schedule_id],
    )


def mark_scheduled_outreach_skipped(
    conn,
    *,
    job: dict[str, Any],
    bucket_at_send: str,
    reason: str,
) -> None:
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'skipped',
               bucket_at_send = ?,
               sequence_number = COALESCE(?, sequence_number),
               error = ?,
               updated_at = CURRENT_TIMESTAMP
         WHERE id = ?
        """,
        [
            bucket_at_send or None,
            job.get("sequence_number"),
            reason[:2000],
            job["id"],
        ],
    )


def _load_scheduled_outreach_sent_at(conn, schedule_id: int) -> datetime | None:
    row = conn.execute(
        """
        SELECT sent_at
        FROM outreach_scheduled_emails
        WHERE id = ?
        LIMIT 1
        """,
        [schedule_id],
    ).fetchone()
    return _as_utc(row[0]) if row else None


def _sequence_slot_scheduled_at(
    conn,
    *,
    share_link_id: int,
    sequence_number: int,
    current_sent_at: datetime,
) -> datetime:
    del conn, share_link_id
    business_days = OUTREACH_SEQUENCE_BUSINESS_DAY_OFFSETS.get(sequence_number)
    if business_days is None:
        raise ValueError(f"Unsupported outreach sequence number: {sequence_number}")
    sent_utc = _as_utc(current_sent_at)
    if sent_utc is None:
        raise ValueError("Follow-up scheduling requires a sent timestamp")
    scheduled_pacific = sent_utc.astimezone(OUTREACH_PACIFIC_ZONE)
    remaining = business_days
    while remaining:
        scheduled_pacific += timedelta(days=1)
        if is_outreach_send_day(scheduled_pacific):
            remaining -= 1
    return scheduled_pacific.astimezone(timezone.utc)


def _active_or_completed_sequence_exists(conn, *, share_link_id: int, sequence_number: int) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM outreach_scheduled_emails
        WHERE share_link_id = ?
          AND COALESCE(sequence_number, CASE WHEN stage = 'first' THEN 1 ELSE 2 END) = ?
          AND status IN ('scheduled', 'processing', 'sent', 'skipped', 'held')
        LIMIT 1
        """,
        [share_link_id, sequence_number],
    ).fetchone()
    return bool(row)


def _schedule_next_outreach_sequence(
    conn,
    *,
    job: dict[str, Any],
    sent_at: datetime,
    bucket_at_send: str,
) -> dict[str, Any] | None:
    current_sequence = _normalize_outreach_sequence_number(job.get("sequence_number"), stage=job.get("stage"))
    if current_sequence >= OUTREACH_SEQUENCE_MAX_SENDS or bucket_at_send == "converted":
        return None
    next_sequence = current_sequence + 1
    if next_sequence > OUTREACH_SEQUENCE_MAX_SENDS:
        return None
    share_link_id = int(job["share_link_id"])
    if is_share_link_recipient_declined(conn, share_link_id):
        return None
    if _active_or_completed_sequence_exists(conn, share_link_id=share_link_id, sequence_number=next_sequence):
        return None
    scheduled_at = _sequence_slot_scheduled_at(
        conn,
        share_link_id=share_link_id,
        sequence_number=next_sequence,
        current_sent_at=sent_at,
    )
    return schedule_outreach_email(
        conn,
        share_link_id=share_link_id,
        stage="followup",
        language=job.get("language") or "EN",
        scheduled_at=scheduled_at,
        created_by="sequence_worker",
        sequence_number=next_sequence,
        parent_send_id=job["id"],
    )


def mark_scheduled_outreach_failed_or_retry(conn, *, job: dict[str, Any], error: str) -> str:
    attempts = int(job.get("attempts") or 0) + 1
    max_attempts = int(job.get("max_attempts") or SCHEDULED_OUTREACH_MAX_ATTEMPTS)
    if attempts < max_attempts:
        conn.execute(
            """
            UPDATE outreach_scheduled_emails
               SET status = 'scheduled',
                   attempts = ?,
                   scheduled_at = CURRENT_TIMESTAMP + INTERVAL '5 minutes',
                   error = ?,
                   updated_at = CURRENT_TIMESTAMP
             WHERE id = ?
            """
            if getattr(conn, "backend_name", "") == "postgres"
            else """
            UPDATE outreach_scheduled_emails
               SET status = 'scheduled',
                   attempts = ?,
                   scheduled_at = datetime(CURRENT_TIMESTAMP, '+5 minutes'),
                   error = ?,
                   updated_at = CURRENT_TIMESTAMP
             WHERE id = ?
            """,
            [attempts, error[:2000], job["id"]],
        )
        return "scheduled"
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'failed',
               attempts = ?,
               error = ?,
               updated_at = CURRENT_TIMESTAMP
         WHERE id = ?
        """,
        [attempts, error[:2000], job["id"]],
    )
    return "failed"


def mark_scheduled_outreach_failed(conn, *, job: dict[str, Any], error: str) -> None:
    attempts = int(job.get("attempts") or 0) + 1
    conn.execute(
        """
        UPDATE outreach_scheduled_emails
           SET status = 'failed',
               attempts = ?,
               error = ?,
               updated_at = CURRENT_TIMESTAMP
         WHERE id = ?
        """,
        [attempts, error[:2000], job["id"]],
    )


def outreach_seed_addresses() -> list[str]:
    addresses: list[str] = []
    for value in str(os.getenv("OUTREACH_SEED_ADDRESSES") or "").split(","):
        email = normalize_outreach_recipient_email(value)
        if email and "@" in email and email not in addresses:
            addresses.append(email)
    return addresses


def process_daily_outreach_seed_emails(conn, *, now: datetime | None = None) -> bool:
    if not outreach_sending_enabled():
        return False
    now_utc = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    now_pacific = now_utc.astimezone(OUTREACH_PACIFIC_ZONE)
    if not (OUTREACH_SEND_WINDOW_START_HOUR_PT <= now_pacific.hour < OUTREACH_SEND_WINDOW_END_HOUR_PT):
        return False
    recipients = outreach_seed_addresses()
    seed_link = str(os.getenv("OUTREACH_SEED_LINK") or "").strip()
    if not recipients or not seed_link:
        return False
    if not seed_link.startswith(("https://", "http://")):
        current_app.logger.warning("OUTREACH_SEED_LINK must be an absolute HTTP(S) URL")
        return False

    ensure_outreach_seed_send_schema(conn)
    seed_date = now_pacific.date()
    mailbox_entries: list[tuple[str, dict[str, Any] | None]] = [
        (str(account["email"]), account) for account in outreach_gmail_accounts()
    ]
    mailbox_entries.append((OUTREACH_ZOHO_FROM_EMAIL, None))
    limits = outreach_limits.settings(conn)
    if limits:
        mailbox_entries = [entry for entry in mailbox_entries if limits.get(entry[0], (False,))[0]]
    processed_any = False
    for mailbox, gmail_account in mailbox_entries:
        for recipient in recipients:
            existing = conn.execute(
                """
                SELECT status
                FROM outreach_seed_sends
                WHERE seed_date = ? AND sending_mailbox = ? AND recipient_email = ?
                LIMIT 1
                """,
                [seed_date, mailbox, recipient],
            ).fetchone()
            existing_status = str(existing[0] or "").strip().lower() if existing else ""
            if existing_status in {"sent", "processing", "failed"}:
                continue
            if existing:
                conn.execute(
                    """
                    UPDATE outreach_seed_sends
                    SET status = 'processing', error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE seed_date = ? AND sending_mailbox = ? AND recipient_email = ?
                    """,
                    [seed_date, mailbox, recipient],
                )
            else:
                conn.execute(
                    """
                    INSERT INTO outreach_seed_sends (
                        seed_date, sending_mailbox, recipient_email, status
                    ) VALUES (?, ?, ?, 'processing')
                    """,
                    [seed_date, mailbox, recipient],
                )
            conn.commit()
            processed_any = True
            rendered = render_first_outreach_email_variant(
                recipient_name="Gokhan",
                share_url=seed_link,
                video_title="How to Turn Long Videos Into Shorts",
                short_title="3 Ways to Make Better Shorts",
                postal_address=_outreach_postal_address(),
                utm_campaign="outreach-seed",
            )
            try:
                if gmail_account is None:
                    send_result = send_zoho_outreach_email(
                        to_email=recipient,
                        subject=rendered["subject"],
                        html=rendered["html"],
                        text=rendered["text"],
                    )
                else:
                    send_result = send_gmail_outreach_email(
                        account=gmail_account,
                        to_email=recipient,
                        subject=rendered["subject"],
                        html=rendered["html"],
                        text=rendered["text"],
                    )
                provider_message_id = str(send_result.get("request_id") or "").strip()
                conn.execute(
                    """
                    UPDATE outreach_seed_sends
                    SET status = 'sent', subject_id = ?, variant_ids = ?,
                        provider_message_id = ?, sent_at = CURRENT_TIMESTAMP,
                        error = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE seed_date = ? AND sending_mailbox = ? AND recipient_email = ?
                    """,
                    [
                        rendered["subject_id"],
                        rendered["variant_ids"],
                        provider_message_id or None,
                        seed_date,
                        mailbox,
                        recipient,
                    ],
                )
                conn.commit()
                current_app.logger.info(
                    "Outreach seed sent mailbox=%s recipient=%s variants=%s sent_at=%s",
                    mailbox,
                    recipient,
                    rendered["variant_ids"],
                    datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:
                conn.execute(
                    """
                    UPDATE outreach_seed_sends
                    SET status = 'failed', error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE seed_date = ? AND sending_mailbox = ? AND recipient_email = ?
                    """,
                    [str(exc)[:2000], seed_date, mailbox, recipient],
                )
                conn.commit()
                current_app.logger.exception(
                    "Outreach seed failed mailbox=%s recipient=%s variants=%s",
                    mailbox,
                    recipient,
                    rendered["variant_ids"],
                )
    return processed_any


def outreach_skip_bucket(conn, job):
    if is_share_link_recipient_declined(
        conn, int(job["share_link_id"]),
        recipient_email_override=str(job.get("recipient_email_override") or ""),
    ):
        return "declined"
    return load_current_outreach_bucket(conn, int(job["share_link_id"]))


def eligible_bucket(conn, job):
    bucket = outreach_skip_bucket(conn, job)
    return bucket, bucket not in ("declined", "converted", "failed")


def process_due_scheduled_outreach_email() -> bool:
    conn = get_db()
    try:
        seed_processed = process_daily_outreach_seed_emails(conn)
        job = claim_due_scheduled_outreach_email(conn)
        if not job:
            return seed_processed
        try:
            current_bucket, eligible = eligible_bucket(conn, job)
            if current_bucket == "declined":
                mark_scheduled_outreach_skipped(
                    conn,
                    job=job,
                    bucket_at_send="declined",
                    reason="recipient_declined",
                )
                conn.commit()
                return True
            if current_bucket == "converted":
                mark_scheduled_outreach_skipped(
                    conn,
                    job=job,
                    bucket_at_send=current_bucket,
                    reason="converted_at_claim_time",
                )
                conn.commit()
                return True
            if not eligible:
                mark_scheduled_outreach_skipped(
                    conn,
                    job=job,
                    bucket_at_send=current_bucket,
                    reason="failed_bucket_transport_retry_only",
                )
                conn.commit()
                return True
            result = send_share_link_outreach_email(
                conn,
                share_link_id=job["share_link_id"],
                stage=job["stage"],
                language=job["language"],
                confirm_resend=False,
                recipient_email_override=str(job.get("recipient_email_override") or ""),
                sequence_number=job.get("sequence_number"),
                bucket_at_send=current_bucket,
                schedule_id=int(job["id"]),
            )
            if not result.get("ok"):
                if result.get("error") in ("mailbox_full", "outreach_sending_paused"):
                    conn.execute("UPDATE outreach_scheduled_emails SET status='scheduled', sender_address=NULL WHERE id=?", [job["id"]])
                    conn.commit()
                    return False
                if result.get("error") == "recently_sent":
                    mark_scheduled_outreach_failed(conn, job=job, error="recently_sent_guard_prevented_duplicate")
                    conn.commit()
                    return True
                raise RuntimeError(str(result.get("error") or "scheduled_send_not_sent"))
            mark_scheduled_outreach_sent(
                conn,
                schedule_id=job["id"],
                provider_message_id=str(result.get("provider_message_id") or ""),
                bucket_at_send=current_bucket,
                sequence_number=job.get("sequence_number"),
            )
            sent_at = _load_scheduled_outreach_sent_at(conn, int(job["id"])) or datetime.now(timezone.utc)
            _schedule_next_outreach_sequence(conn, job=job, sent_at=sent_at, bucket_at_send=current_bucket)
            conn.commit()
            return True
        except Exception as exc:
            try:
                mark_scheduled_outreach_failed_or_retry(conn, job=job, error=str(exc) or exc.__class__.__name__)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return True
    finally:
        conn.close()
