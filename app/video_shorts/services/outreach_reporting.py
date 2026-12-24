from __future__ import annotations

import html
import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, Optional
from zoneinfo import ZoneInfo

from app.video_shorts.services.db import get_db, get_db_readonly
from app.video_shorts.services.discovery_health import evaluate_discovery_health
from app.video_shorts.services.discovery_blocklist import discovery_lead_blocked_sql
from app.video_shorts.services.discovery_hunter import hunter_usage_status
from app.video_shorts.services.email_verification import send_resend_email


logger = logging.getLogger(__name__)
PT = ZoneInfo("America/Los_Angeles")
REPORT_HOUR_PT = 18
REPORT_DAYS = 7
REPORT_STATE_PREFIX = "daily_outreach_report:"

OUTREACH_TEST_SHARE_LINK_IDS = (99, 171, 194)
OUTREACH_TEST_DOMAINS = (
    "mintistudio.com",
    "example.com",
    "yoursite.com",
    "slotbeer.com",
)


def _stored_lead_category_sql(alias: str = "dl") -> str:
    return (
        f"COALESCE(NULLIF(trim(COALESCE({alias}.content_category, '')), ''), "
        f"NULLIF(trim(COALESCE({alias}.category, '')), ''), 'Uncategorized')"
    )


def outreach_account_filter_sql(
    alias: str,
    *,
    email_column: str,
    name_column: str,
    id_column: str = "",
) -> str:
    """Shared internal/test-account exclusion used by reports and admin funnels."""
    email_expr = f"lower(trim(coalesce({alias}.{email_column}, '')))"
    name_expr = f"lower(trim(coalesce({alias}.{name_column}, '')))"
    clauses = [
        *(
            f"right({email_expr}, {len(domain) + 1}) <> '@{domain}'"
            for domain in OUTREACH_TEST_DOMAINS
        ),
        f"substr({name_expr}, 1, 4) <> 'test'",
        f"strpos({name_expr}, ' test') = 0",
        f"substr({email_expr}, 1, 4) <> 'test'",
        f"strpos({email_expr}, '+test@') = 0",
    ]
    if id_column:
        excluded_ids = ", ".join(str(value) for value in OUTREACH_TEST_SHARE_LINK_IDS)
        clauses.insert(0, f"CAST({alias}.{id_column} AS BIGINT) NOT IN ({excluded_ids})")
    return " AND ".join(clauses)


def outreach_user_filter_sql(alias: str = "u") -> str:
    """Exclude internal/test users, including users attached to TEST brands."""
    account_filter = outreach_account_filter_sql(alias, email_column="email", name_column="name")
    return (
        f"({account_filter}) AND NOT EXISTS ("
        "SELECT 1 FROM shorts_brands report_brand "
        f"WHERE CAST(report_brand.owner_user_id AS VARCHAR) = CAST({alias}.id AS VARCHAR) "
        "AND substr(lower(trim(COALESCE(report_brand.name, ''))), 1, 4) = 'test'"
        ")"
    )


def _metadata_text_sql(conn, field_name: str, alias: str = "ue") -> str:
    if getattr(conn, "backend_name", "") == "postgres":
        return f"NULLIF({alias}.metadata->>'{field_name}', '')"
    return f"NULLIF(json_extract_string({alias}.metadata, '$.{field_name}'), '')"


def share_watch_clean_event_sql(conn, alias: str = "ue") -> str:
    internal = _metadata_text_sql(conn, "is_internal", alias)
    bot = _metadata_text_sql(conn, "is_bot", alias)
    return (
        f"lower(coalesce({internal}, '')) NOT IN ('true', '1', 'yes', 'on') "
        f"AND lower(coalesce({bot}, '')) NOT IN ('true', '1', 'yes', 'on')"
    )


def _as_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _date_key(value: Any) -> str:
    parsed = _as_utc(value)
    return parsed.astimezone(PT).date().isoformat() if parsed else ""


def _json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _bucket_dates(today: date) -> list[date]:
    return [today - timedelta(days=offset) for offset in range(REPORT_DAYS - 1, -1, -1)]


def _bounds(days: list[date]) -> tuple[datetime, datetime]:
    start = datetime.combine(days[0], time.min, tzinfo=PT).astimezone(timezone.utc)
    end = datetime.combine(days[-1] + timedelta(days=1), time.min, tzinfo=PT).astimezone(timezone.utc)
    return start, end


def _empty_counts(days: Iterable[date]) -> Dict[str, int]:
    return {day.isoformat(): 0 for day in days}


def _count_timestamps(rows: Iterable[Any], counts: Dict[str, int], *, index: int = 0) -> None:
    for row in rows:
        key = _date_key(row[index])
        if key in counts:
            counts[key] += 1


def _origin_sql(conn, alias: str = "j") -> str:
    if getattr(conn, "backend_name", "") == "postgres":
        return f"COALESCE({alias}.payload_json->>'job_origin', '')"
    return f"COALESCE(json_extract_string({alias}.payload_json, '$.job_origin'), '')"


def _discovery_supply_warnings(queued_keywords: int, channel_values: list[int]) -> list[str]:
    warnings: list[str] = []
    if queued_keywords < 20:
        warnings.append(f"keyword queue low: {queued_keywords} queued (<20, about one day left)")
    if len(channel_values) >= 2 and channel_values[-2:] == [0, 0]:
        warnings.append("channels discovered = 0 for 2 consecutive days")
    return warnings


def collect_outreach_report(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The single shared definition for the daily outreach audit/report metrics."""
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    today = now_utc.astimezone(PT).date()
    days = _bucket_dates(today)
    start_utc, end_utc = _bounds(days)
    counts = {
        "channels_discovered": _empty_counts(days),
        "leads_promoted": _empty_counts(days),
        "demos_ready": _empty_counts(days),
        "first_emails_sent": _empty_counts(days),
        "followups_sent": _empty_counts(days),
        "unique_link_clicks": _empty_counts(days),
        "magic_link_activated": _empty_counts(days),
        "yes_clicked": _empty_counts(days),
        "autopilot_started": _empty_counts(days),
        "youtube_connected": _empty_counts(days),
        "password_set": _empty_counts(days),
    }
    conn = get_db_readonly()
    try:
        _count_timestamps(
            conn.execute(
                "SELECT first_seen_at FROM discovery_leads WHERE first_seen_at >= ? AND first_seen_at < ?",
                [start_utc, end_utc],
            ).fetchall(),
            counts["channels_discovered"],
        )
        _count_timestamps(
            conn.execute(
                """
                SELECT promoted_at
                FROM discovery_leads
                WHERE promoted_at >= ? AND promoted_at < ?
                  AND autopilot_lead_id IS NOT NULL
                """,
                [start_utc, end_utc],
            ).fetchall(),
            counts["leads_promoted"],
        )

        lead_filter = outreach_account_filter_sql(
            "l", email_column="creator_email", name_column="creator_name"
        )
        _count_timestamps(
            conn.execute(
                f"""
                SELECT e.created_at
                FROM lead_pipeline_events e
                JOIN autopilot_leads l ON CAST(l.id AS VARCHAR) = CAST(e.lead_id AS VARCHAR)
                WHERE e.event_type = 'watch_page_created'
                  AND e.created_at >= ? AND e.created_at < ?
                  AND {lead_filter}
                """,
                [start_utc, end_utc],
            ).fetchall(),
            counts["demos_ready"],
        )

        share_filter = outreach_account_filter_sql(
            "sl",
            email_column="recipient_email",
            name_column="recipient_name",
            id_column="id",
        )
        send_rows = conn.execute(
            f"""
            SELECT CAST(sl.id AS VARCHAR), 1, sl.emailed_at
            FROM short_share_links sl
            WHERE sl.emailed_at >= ? AND sl.emailed_at < ? AND {share_filter}
            UNION ALL
            SELECT CAST(sl.id AS VARCHAR), 2, sl.followup_sent_at
            FROM short_share_links sl
            WHERE sl.followup_sent_at >= ? AND sl.followup_sent_at < ? AND {share_filter}
              AND NOT EXISTS (
                SELECT 1
                FROM outreach_scheduled_emails legacy_check
                WHERE legacy_check.share_link_id = sl.id
                  AND lower(COALESCE(legacy_check.status, '')) = 'sent'
                  AND COALESCE(
                    legacy_check.sequence_number,
                    CASE WHEN lower(legacy_check.stage) = 'first' THEN 1 ELSE 2 END
                  ) >= 2
              )
            UNION ALL
            SELECT CAST(ose.share_link_id AS VARCHAR),
                   COALESCE(ose.sequence_number, CASE WHEN lower(ose.stage) = 'first' THEN 1 ELSE 2 END),
                   ose.sent_at
            FROM outreach_scheduled_emails ose
            JOIN short_share_links sl ON sl.id = ose.share_link_id
            WHERE lower(COALESCE(ose.status, '')) = 'sent'
              AND ose.sent_at >= ? AND ose.sent_at < ? AND {share_filter}
            """,
            [start_utc, end_utc, start_utc, end_utc, start_utc, end_utc],
        ).fetchall()
        unique_sends: Dict[tuple[str, int], datetime] = {}
        for row in send_rows:
            sent_at = _as_utc(row[2])
            if not sent_at:
                continue
            key = (str(row[0]), int(row[1] or 0))
            if key not in unique_sends or sent_at < unique_sends[key]:
                unique_sends[key] = sent_at
        for (_link_id, sequence), sent_at in unique_sends.items():
            key = _date_key(sent_at)
            target = "first_emails_sent" if sequence == 1 else "followups_sent"
            if key in counts[target]:
                counts[target][key] += 1

        share_id = _metadata_text_sql(conn, "share_link_id")
        token = _metadata_text_sql(conn, "token")
        clean_click = share_watch_clean_event_sql(conn)
        click_rows = conn.execute(
            f"""
            SELECT
              COALESCE(NULLIF(CAST(sl.autopilot_lead_id AS VARCHAR), ''),
                       lower(NULLIF(sl.recipient_email, '')), CAST(sl.id AS VARCHAR)) AS recipient_key,
              ue.created_at,
              COALESCE(c.channel_name, dl.channel_title, l.creator_name, sl.recipient_name, 'Unknown') AS channel_name,
              {_stored_lead_category_sql('dl')} AS category
            FROM user_events ue
            JOIN short_share_links sl
              ON ({share_id} IS NOT NULL AND {share_id} = CAST(sl.id AS VARCHAR))
              OR ({share_id} IS NULL AND {token} = sl.token)
            LEFT JOIN autopilot_leads l
              ON CAST(l.id AS VARCHAR) = CAST(sl.autopilot_lead_id AS VARCHAR)
            LEFT JOIN youtube_channels c ON c.channel_id = l.channel_id
            LEFT JOIN discovery_leads dl
              ON CAST(dl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
            WHERE ue.event_name = 'share_view'
              AND ue.created_at >= ? AND ue.created_at < ?
              AND {clean_click}
              AND {share_filter}
            """,
            [start_utc, end_utc],
        ).fetchall()
        seen_clicks: set[tuple[str, str]] = set()
        clicked_today: Dict[str, Dict[str, str]] = {}
        for row in click_rows:
            day_key = _date_key(row[1])
            click_key = (str(row[0]), day_key)
            if day_key in counts["unique_link_clicks"] and click_key not in seen_clicks:
                seen_clicks.add(click_key)
                counts["unique_link_clicks"][day_key] += 1
            if day_key == today.isoformat():
                clicked_today.setdefault(
                    str(row[0]),
                    {"channel_name": str(row[2] or "Unknown"), "category": str(row[3] or "Uncategorized")},
                )

        user_filter = outreach_user_filter_sql("u")

        activation_rows = conn.execute(
            f"""
            SELECT COALESCE(
                     (SELECT CAST(al.id AS VARCHAR)
                      FROM autopilot_leads al
                      WHERE CAST(al.user_id AS VARCHAR) = CAST(ue.user_id AS VARCHAR)
                      ORDER BY al.created_at DESC NULLS LAST, al.id DESC
                      LIMIT 1),
                     CAST(ue.user_id AS VARCHAR)
                   ) AS lead_key,
                   ue.created_at
            FROM user_events ue
            JOIN shorts_users u ON CAST(u.id AS VARCHAR) = CAST(ue.user_id AS VARCHAR)
            WHERE ue.event_name = 'magic_link_activated'
              AND ue.created_at >= ? AND ue.created_at < ?
              AND lower(COALESCE(u.role, '')) <> 'admin'
              AND {clean_click}
              AND {user_filter}
            ORDER BY ue.created_at ASC
            """,
            [start_utc, end_utc],
        ).fetchall()
        seen_activations: set[tuple[str, str]] = set()
        for row in activation_rows:
            day_key = _date_key(row[1])
            activation_key = (str(row[0]), day_key)
            if activation_key in seen_activations:
                continue
            seen_activations.add(activation_key)
            if day_key in counts["magic_link_activated"]:
                counts["magic_link_activated"][day_key] += 1

        yes_rows = conn.execute(
            f"""
            SELECT COALESCE(NULLIF(CAST(sl.autopilot_lead_id AS VARCHAR), ''),
                            lower(NULLIF(sl.recipient_email, '')), CAST(sl.id AS VARCHAR)) AS lead_key,
                   ue.created_at
            FROM user_events ue
            JOIN short_share_links sl
              ON ({share_id} IS NOT NULL AND {share_id} = CAST(sl.id AS VARCHAR))
              OR ({share_id} IS NULL AND {token} = sl.token)
            WHERE ue.event_name = 'share_yes_intent'
              AND ue.created_at >= ? AND ue.created_at < ?
              AND {clean_click}
              AND {share_filter}
            ORDER BY ue.created_at ASC
            """,
            [start_utc, end_utc],
        ).fetchall()
        seen_yes: set[tuple[str, str]] = set()
        for row in yes_rows:
            day_key = _date_key(row[1])
            yes_key = (str(row[0]), day_key)
            if day_key in counts["yes_clicked"] and yes_key not in seen_yes:
                seen_yes.add(yes_key)
                counts["yes_clicked"][day_key] += 1

        autopilot_rows = conn.execute(
            f"""
            SELECT CAST(u.id AS VARCHAR), u.service_mode_chosen_at
            FROM shorts_users u
            WHERE lower(COALESCE(u.service_mode, '')) = 'autopilot'
              AND u.service_mode_chosen_at >= ? AND u.service_mode_chosen_at < ?
              AND lower(COALESCE(u.role, '')) <> 'admin'
              AND {user_filter}
            """,
            [start_utc, end_utc],
        ).fetchall()
        _count_timestamps(autopilot_rows, counts["autopilot_started"], index=1)

        platform = _metadata_text_sql(conn, "platform")
        event_rows = conn.execute(
            f"""
            SELECT CAST(ue.user_id AS VARCHAR), ue.event_name, ue.created_at
            FROM user_events ue
            JOIN shorts_users u ON CAST(u.id AS VARCHAR) = CAST(ue.user_id AS VARCHAR)
            WHERE ue.event_name IN ('channel_connected', 'password_set')
              AND ue.created_at >= ? AND ue.created_at < ?
              AND lower(COALESCE(u.role, '')) <> 'admin'
              AND {clean_click}
              AND {user_filter}
              AND (
                ue.event_name <> 'channel_connected'
                OR lower(COALESCE(NULLIF(ue.platform, ''), {platform}, '')) = 'youtube'
              )
            ORDER BY ue.created_at ASC
            """,
            [start_utc, end_utc],
        ).fetchall()
        seen_user_events: set[tuple[str, str, str]] = set()
        for row in event_rows:
            day_key = _date_key(row[2])
            metric = "youtube_connected" if str(row[1]) == "channel_connected" else "password_set"
            event_key = (str(row[0]), metric, day_key)
            if day_key in counts[metric] and event_key not in seen_user_events:
                seen_user_events.add(event_key)
                counts[metric][day_key] += 1

        discovery_blocked = discovery_lead_blocked_sql("dl")
        ready_pool = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM discovery_leads dl
                WHERE dl.icp_fit IS TRUE
                  AND COALESCE(dl.creator_email, '') <> ''
                  AND COALESCE(CAST(dl.autopilot_lead_id AS VARCHAR), '') = ''
                  AND COALESCE(dl.status, '') NOT IN ('already_lead', 'dismissed')
                  AND NOT ({discovery_blocked})
                  AND NOT EXISTS (
                    SELECT 1 FROM autopilot_leads al
                    WHERE al.youtube_channel_id = dl.youtube_channel_id
                  )
                """
            ).fetchone()[0]
            or 0
        )
        awaiting_enrichment = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM discovery_leads
                WHERE status IN ('icp_qualified', 'email_failed')
                  AND COALESCE(creator_email, '') = ''
                """
            ).fetchone()[0]
            or 0
        )
        queued_keywords = int(
            conn.execute(
                "SELECT COUNT(*) FROM keyword_queue WHERE lower(COALESCE(status, '')) = 'queued'"
            ).fetchone()[0]
            or 0
        )
        origin = _origin_sql(conn)
        queue_row = conn.execute(
            f"""
            SELECT
              COUNT(*) FILTER (WHERE j.status = 'queued'),
              COUNT(*) FILTER (WHERE j.status = 'processing')
            FROM shorts_render_jobs j
            WHERE {origin} = 'discovery_demo'
            """
        ).fetchone()
        discovery_queued = int((queue_row[0] if queue_row else 0) or 0)
        discovery_processing = int((queue_row[1] if queue_row else 0) or 0)
        stuck_cutoff = now_utc - timedelta(hours=48)
        legacy_cutoff = now_utc - timedelta(days=30)
        stuck_row = conn.execute(
            f"""
            SELECT
              COUNT(*) FILTER (
                WHERE COALESCE(latest.last_event_at, l.created_at) <= ?
                  AND COALESCE(latest.last_event_at, l.created_at) > ?
                  AND COALESCE(l.pipeline_state, 'new') NOT IN ('new', 'awaiting_approval')
                  AND NOT EXISTS (
                    SELECT 1
                    FROM short_share_links sl
                    JOIN outreach_scheduled_emails ose ON ose.share_link_id = sl.id
                    WHERE CAST(sl.autopilot_lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
                      AND lower(COALESCE(ose.status, '')) IN ('scheduled', 'processing')
                      AND ose.scheduled_at > CURRENT_TIMESTAMP
                  )
              ),
              COUNT(*) FILTER (
                WHERE COALESCE(latest.last_event_at, l.created_at) <= ?
              ),
              COUNT(*) FILTER (
                WHERE COALESCE(latest.last_event_at, l.created_at) <= ?
                  AND COALESCE(latest.last_event_at, l.created_at) > ?
                  AND COALESCE(l.pipeline_state, 'new') IN ('new', 'awaiting_approval')
              )
            FROM autopilot_leads l
            LEFT JOIN LATERAL (
              SELECT MAX(e.created_at) AS last_event_at
              FROM lead_pipeline_events e
              WHERE CAST(e.lead_id AS VARCHAR) = CAST(l.id AS VARCHAR)
            ) latest ON TRUE
            WHERE COALESCE(l.pipeline_state, 'new') NOT IN ('sent', 'failed')
              AND {lead_filter}
            """,
            [stuck_cutoff, legacy_cutoff, legacy_cutoff, stuck_cutoff, legacy_cutoff],
        ).fetchone()
        stuck_last_30d = int((stuck_row[0] if stuck_row else 0) or 0)
        legacy_stale = int((stuck_row[1] if stuck_row else 0) or 0)
        needs_your_action = int((stuck_row[2] if stuck_row else 0) or 0)
        first_queue_row = conn.execute(
            """
            SELECT COUNT(*) FROM outreach_scheduled_emails
            WHERE lower(COALESCE(stage, '')) = 'first'
              AND lower(COALESCE(status, '')) IN ('scheduled', 'processing')
            """
        ).fetchone()
        first_email_queue = int((first_queue_row[0] if first_queue_row else 0) or 0)
        from app.video_shorts.services.outreach_limits import history, settings
        boxes = next(iter(history(conn, now_utc).values())) if settings(conn) else {}
        hunter_usage = hunter_usage_status(conn, now=now_utc)
    finally:
        conn.close()

    health = evaluate_discovery_health(
        gate_reason=None,
        in_night_window=False,
        dry_run=True,
        send_alerts=False,
        now=now_utc,
    )
    demo_ingest_success = health.get("demo_ingest_success") or {}
    demo_ingest_today = demo_ingest_success.get("today") or {}
    demo_ingest_7d = demo_ingest_success.get("last_7_days") or {}
    active_health_reasons = {
        item["reason"] for item in health.get("conditions", []) if item.get("active")
    }
    warnings: list[str] = []
    if first_email_queue == 0 and ready_pool > 0:
        warnings.append("first-email queue empty")
    if "old_discovery_queue_with_zero_processing" in active_health_reasons:
        warnings.append("discovery queue stalled")
    if stuck_last_30d > 0:
        warnings.append(f"{stuck_last_30d} lead(s) stuck >48h (last 30 days)")
    if int(health.get("disk_usage_pct") or 0) >= 70:
        warnings.append(f"disk {int(health.get('disk_usage_pct') or 0)}%")
    channel_values = [counts["channels_discovered"][day.isoformat()] for day in days]
    warnings.extend(_discovery_supply_warnings(queued_keywords, channel_values))
    if hunter_usage.get("limit_reached"):
        warnings.append("Hunter limit reached")

    rows = [
        ("Channels discovered", "channels_discovered"),
        ("Leads promoted", "leads_promoted"),
        ("Demos ready (watch pages created)", "demos_ready"),
        ("First emails sent", "first_emails_sent"),
        ("Follow-up emails sent", "followups_sent"),
        ("Email link clicks (unique)", "unique_link_clicks"),
        ("Magic link activated", "magic_link_activated"),
        ("Yes clicked", "yes_clicked"),
        ("Autopilot started", "autopilot_started"),
        ("YouTube connected", "youtube_connected"),
        ("Password set", "password_set"),
    ]
    return {
        "generated_at": now_utc.isoformat(),
        "today_pt": today.isoformat(),
        "boxes": boxes,
        "dates": [day.isoformat() for day in days],
        "rows": [
            {
                "label": label,
                "key": key,
                "values": [counts[key][day.isoformat()] for day in days],
                "total": sum(counts[key].values()),
            }
            for label, key in rows
        ],
        "status": {
            "promotable_ready_pool": ready_pool,
            "awaiting_email_enrichment": awaiting_enrichment,
            "queued_keywords": queued_keywords,
            "discovery_jobs_queued": discovery_queued,
            "discovery_jobs_processing": discovery_processing,
            "leads_stuck_over_48h_last_30d": stuck_last_30d,
            "needs_your_action": needs_your_action,
            "legacy_stale_over_30d": legacy_stale,
            "root_disk_pct": int(health.get("disk_usage_pct") or 0),
            "demo_ingest_today": demo_ingest_today,
            "demo_ingest_7d": demo_ingest_7d,
            "first_email_queue": first_email_queue,
            "hunter_calls": int(hunter_usage.get("calls") or 0),
            "hunter_credits_used": float(hunter_usage.get("credits_used") or 0),
            "hunter_credits_reserved": float(hunter_usage.get("credits_reserved") or 0),
            "hunter_credit_guard": float(hunter_usage.get("credits_guarded") or 0),
            "hunter_credit_limit": int(hunter_usage.get("limit") or 0),
            "hunter_limit_reached": bool(hunter_usage.get("limit_reached")),
        },
        "clicked_today": sorted(clicked_today.values(), key=lambda item: item["channel_name"].lower()),
        "warnings": warnings,
    }


def render_outreach_report(report: Dict[str, Any]) -> Dict[str, str]:
    warnings = list(report.get("warnings") or [])
    suffix = "OK" if not warnings else f"⚠️ {warnings[0]}" + (f" +{len(warnings) - 1}" if len(warnings) > 1 else "")
    subject = f"Minti Outreach — {report['today_pt']} · {suffix}"
    dates = list(reversed(report["dates"]))
    date_headings = [
        f"{date.fromisoformat(value).strftime('%a')} {date.fromisoformat(value).day}"
        for value in dates
    ]
    heading = [*date_headings, "7 days"]
    text_lines = [subject, "", "Metric | " + " | ".join(heading)]
    for row in report["rows"]:
        display_values = [*reversed(row["values"]), row["total"]]
        text_lines.append(f"{row['label']} | " + " | ".join(str(value) for value in display_values))
    status = report["status"]
    text_lines.extend(
        [
            "",
            "Current status",
            f"Promotable ready pool: {status['promotable_ready_pool']}",
            f"Awaiting email enrichment: {status['awaiting_email_enrichment']}",
            f"Hunter this month: {status.get('hunter_calls', 0)} calls · {status.get('hunter_credits_used', 0):g} / {status.get('hunter_credit_limit', 0)} credits used"
            + (f" · {status.get('hunter_credits_reserved', 0):g} reserved" if status.get("hunter_credits_reserved") else "")
            + (" · Hunter limit reached" if status.get("hunter_limit_reached") else ""),
            f"Queued discovery keywords: {status.get('queued_keywords', 0)}",
            f"Discovery jobs: {status['discovery_jobs_queued']} queued / {status['discovery_jobs_processing']} processing",
            f"Stuck >48h (last 30 days): {status['leads_stuck_over_48h_last_30d']}",
            f"Needs your action: {status.get('needs_your_action', 0)}",
            f"Legacy stale (state unchanged >30 days): {status['legacy_stale_over_30d']}",
            f"Root disk: {status['root_disk_pct']}%",
            "Demo ingest success today: "
            + (f"{status.get('demo_ingest_today', {}).get('success_rate_pct')}% "
               f"({status.get('demo_ingest_today', {}).get('succeeded', 0)}/"
               f"{status.get('demo_ingest_today', {}).get('terminal_jobs', 0)})"
               if status.get('demo_ingest_today', {}).get('success_rate_pct') is not None else "n/a"),
            "Demo ingest success last 7 days: "
            + (f"{status.get('demo_ingest_7d', {}).get('success_rate_pct')}% "
               f"({status.get('demo_ingest_7d', {}).get('succeeded', 0)}/"
               f"{status.get('demo_ingest_7d', {}).get('terminal_jobs', 0)})"
               if status.get('demo_ingest_7d', {}).get('success_rate_pct') is not None else "n/a"),
            "",
            "Clicked today",
        ]
    )
    clicked = report.get("clicked_today") or []
    text_lines.extend(
        [f"- {item['channel_name']} — {item['category']}" for item in clicked]
        if clicked
        else ["none"]
    )
    if warnings:
        text_lines.extend(["", "Warnings", *[f"- {reason}" for reason in warnings]])

    th_style = "padding:8px;border:1px solid #d7e2df;background:#eefbf7;font-size:12px;white-space:nowrap"
    td_style = "padding:8px;border:1px solid #d7e2df;text-align:center;font-size:13px"
    first_style = td_style + ";text-align:left;font-weight:600;white-space:nowrap"
    header_html = "".join(f"<th style=\"{th_style}\">{html.escape(value)}</th>" for value in ["Metric", *heading])
    row_html = "".join(
        "<tr>"
        f"<td style=\"{first_style}\">{html.escape(row['label'])}</td>"
        + "".join(f"<td style=\"{td_style}\">{int(value)}</td>" for value in [*reversed(row["values"]), row["total"]])
        + "</tr>"
        for row in report["rows"]
    )
    status_items = "".join(
        f"<li style='margin:4px 0'><strong>{html.escape(label)}:</strong> {html.escape(str(value))}</li>"
        for label, value in (
            ("Promotable ready pool", status["promotable_ready_pool"]),
            ("Awaiting email enrichment", status["awaiting_email_enrichment"]),
            (
                "Hunter this month",
                f"{status.get('hunter_calls', 0)} calls · {status.get('hunter_credits_used', 0):g} / {status.get('hunter_credit_limit', 0)} credits used"
                + (f" · {status.get('hunter_credits_reserved', 0):g} reserved" if status.get("hunter_credits_reserved") else "")
                + (" · Hunter limit reached" if status.get("hunter_limit_reached") else ""),
            ),
            ("Queued discovery keywords", status.get("queued_keywords", 0)),
            ("Discovery jobs", f"{status['discovery_jobs_queued']} queued / {status['discovery_jobs_processing']} processing"),
            ("Stuck >48h (last 30 days)", status["leads_stuck_over_48h_last_30d"]),
            ("Needs your action", status.get("needs_your_action", 0)),
            ("Legacy stale (state unchanged >30 days)", status["legacy_stale_over_30d"]),
            ("Root disk", f"{status['root_disk_pct']}%"),
            (
                "Demo ingest success today",
                f"{status.get('demo_ingest_today', {}).get('success_rate_pct')}% "
                f"({status.get('demo_ingest_today', {}).get('succeeded', 0)}/"
                f"{status.get('demo_ingest_today', {}).get('terminal_jobs', 0)})"
                if status.get('demo_ingest_today', {}).get('success_rate_pct') is not None else "n/a",
            ),
            (
                "Demo ingest success last 7 days",
                f"{status.get('demo_ingest_7d', {}).get('success_rate_pct')}% "
                f"({status.get('demo_ingest_7d', {}).get('succeeded', 0)}/"
                f"{status.get('demo_ingest_7d', {}).get('terminal_jobs', 0)})"
                if status.get('demo_ingest_7d', {}).get('success_rate_pct') is not None else "n/a",
            ),
        )
    )
    clicked_html = (
        "<ul style='margin:0;padding-left:20px'>"
        + "".join(
            f"<li style='margin:4px 0'>{html.escape(item['channel_name'])} — {html.escape(item['category'])}</li>"
            for item in clicked
        )
        + "</ul>"
        if clicked
        else "<p style='margin:0;color:#52615d'>none</p>"
    )
    warning_html = ""
    if warnings:
        warning_html = (
            "<div style='margin:16px 0;padding:12px;border-radius:10px;background:#fff4e5;color:#7a3e00'>"
            "<strong>Warnings</strong><ul style='margin:8px 0 0;padding-left:20px'>"
            + "".join(f"<li>{html.escape(reason)}</li>" for reason in warnings)
            + "</ul></div>"
        )
    lines = [f"{address} · {new} new / {fu} FU / {failed} failed"
             for address, (new, fu, failed) in report.get("boxes", {}).items()]
    text_lines.extend(lines)
    html_body = f"""
    <div style="font-family:Arial,sans-serif;color:#17211f;line-height:1.45;max-width:760px;margin:0 auto">
      <h2 style="margin:0 0 14px">Minti Outreach — {html.escape(report['today_pt'])}</h2>
      {'<br>'.join(html.escape(line) for line in lines)}
      {warning_html}
      <div style="overflow-x:auto;-webkit-overflow-scrolling:touch">
        <table role="presentation" style="border-collapse:collapse;width:100%;min-width:720px">
          <thead><tr>{header_html}</tr></thead><tbody>{row_html}</tbody>
        </table>
      </div>
      <h3 style="margin:20px 0 6px">Current status</h3><ul style="margin:0;padding-left:20px">{status_items}</ul>
      <h3 style="margin:20px 0 6px">Clicked today</h3>{clicked_html}
    </div>
    """.strip()
    return {"subject": subject, "html": html_body, "text": "\n".join(text_lines) + "\n"}


def _admin_recipients() -> list[str]:
    recipient = (os.getenv("ADMIN_NOTIFICATION_EMAIL") or "info@mintistudio.com").strip()
    return [recipient] if "@" in recipient else []


def send_outreach_report(report: Dict[str, Any], *, test: bool = False) -> list[Dict[str, Any]]:
    rendered = render_outreach_report(report)
    subject = f"[TEST] {rendered['subject']}" if test else rendered["subject"]
    results = []
    for recipient in _admin_recipients():
        result = send_resend_email(
            to_email=recipient,
            subject=subject,
            html=rendered["html"],
            text=rendered["text"],
            from_display_name="Minti Studio",
            error_message="Daily outreach report could not be sent.",
        )
        results.append({"recipient": recipient, **result})
    return results


def next_report_run_pt(*, now: Optional[datetime] = None) -> datetime:
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    local = now_utc.astimezone(PT)
    candidate = datetime.combine(local.date(), time(REPORT_HOUR_PT), tzinfo=PT)
    if local >= candidate:
        candidate += timedelta(days=1)
    return candidate


def _claim_report_day(report_date: date, now_utc: datetime) -> bool:
    conn = get_db()
    try:
        row = conn.execute(
            """
            INSERT INTO shorts_scheduler_state (
                name, last_tick_at, last_worker_id, last_gap_alerted_at, updated_at
            )
            VALUES (?, ?, 'daily_outreach_report', NULL, CURRENT_TIMESTAMP)
            ON CONFLICT(name) DO NOTHING
            RETURNING name
            """,
            [f"{REPORT_STATE_PREFIX}{report_date.isoformat()}", now_utc],
        ).fetchone()
        conn.commit()
        return bool(row)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _release_report_day(report_date: date) -> None:
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM shorts_scheduler_state WHERE name = ? AND last_worker_id = 'daily_outreach_report'",
            [f"{REPORT_STATE_PREFIX}{report_date.isoformat()}"],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        logger.exception("Could not release failed daily outreach report claim")
    finally:
        conn.close()


def process_scheduled_outreach_report(*, now: Optional[datetime] = None) -> bool:
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    local = now_utc.astimezone(PT)
    if local.hour < REPORT_HOUR_PT:
        return False
    if not _claim_report_day(local.date(), now_utc):
        return False
    try:
        report = collect_outreach_report(now=now_utc)
        send_outreach_report(report)
        logger.info("Daily outreach report sent report_date_pt=%s", local.date().isoformat())
        return True
    except Exception:
        _release_report_day(local.date())
        raise
