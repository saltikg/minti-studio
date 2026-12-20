from __future__ import annotations

import re
import json
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.video_shorts.config import OUTREACH_MAX_SUBS
from app.video_shorts.services.db import table_columns
from app.video_shorts.services.niche_outreach_phase_a import (
    COHORT_TABLE,
    _lead_ever_emailed,
    refresh_exclusions_and_ready,
    verify_public_email,
)
from app.video_shorts.services.outreach_email_send import is_recipient_declined
from app.video_shorts.services.outreach_reporting import (
    OUTREACH_TEST_DOMAINS,
    outreach_account_filter_sql,
)
from app.video_shorts.services.discovery_hunter import hunter_usage_status


LOOKUP_STATUS_COLUMN = "manual_email_lookup_status"
LOOKUP_NOTE_COLUMN = "manual_email_lookup_note"
LOOKUP_AT_COLUMN = "manual_email_lookup_at"
VALID_EMAIL_STATES = {"valid", "verified", "deliverable", "safe", "accept_all", "mx_valid"}
MENOPAUSE_DISCOVERY_CATEGORY = "Women's Hormones & Midlife Health"
MENOPAUSE_PRIMARY_FOCUS = "hormones_midlife_health"
MENOPAUSE_RELATED_DISCOVERY_CATEGORIES = (
    MENOPAUSE_DISCOVERY_CATEGORY,
    "Menopause & perimenopause",
)
MENOPAUSE_EMAIL_TARGET = 200
PT = ZoneInfo("America/Los_Angeles")
LOOKUP_SOURCES = {"youtube_about", "website", "instagram", "linkedin", "hunter", "other"}
URL_RE = re.compile(r"https?://[^\s<>\]\[()\"']+", re.I)


class DiscoveryEmailLookupError(ValueError):
    pass


def _clean(value: Any) -> str:
    return str(value or "").strip()


def require_email_lookup_schema(conn) -> None:
    columns = table_columns(conn, "discovery_leads")
    required = {LOOKUP_STATUS_COLUMN, LOOKUP_NOTE_COLUMN, LOOKUP_AT_COLUMN}
    missing = sorted(required - columns)
    if missing:
        raise DiscoveryEmailLookupError(
            "Email lookup storage is not installed: " + ", ".join(missing)
        )


def _lead_category_sql(conn, alias: str = "d") -> str:
    columns = table_columns(conn, "discovery_leads")
    values = []
    if "content_category" in columns:
        values.append(f"NULLIF({alias}.content_category, '')")
    if "category" in columns:
        values.append(f"NULLIF({alias}.category, '')")
    if "raw_json" in columns:
        values.extend((f"{alias}.raw_json->>'category'", f"{alias}.raw_json->>'niche'"))
    values.append("''")
    return f"COALESCE({', '.join(values)})"


def list_email_lookup_categories(conn) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    if table_columns(conn, "niches"):
        rows = conn.execute(
            """
            SELECT slug, name
            FROM niches
            WHERE COALESCE(status, 'active') = 'active'
            ORDER BY lower(name), slug
            """
        ).fetchall()
        options.extend(
            {"key": f"niche:{_clean(row[0])}", "label": _clean(row[1]), "group": "Your Niche"}
            for row in rows
            if _clean(row[0])
        )
    if table_columns(conn, "discovery_categories"):
        rows = conn.execute(
            """
            SELECT id, name
            FROM discovery_categories
            WHERE COALESCE(status, 'active') NOT IN ('excluded', 'dropped')
            ORDER BY lower(name), id
            """
        ).fetchall()
        options.extend(
            {"key": f"discovery:{row[0]}", "label": _clean(row[1]), "group": "Discovery"}
            for row in rows
            if _clean(row[1])
        )
    return options


def _category_base_sql(conn, category_key: str) -> tuple[str, list[Any], dict[str, str]]:
    kind, separator, raw_identifier = _clean(category_key).partition(":")
    if not separator or kind not in {"niche", "discovery"} or not raw_identifier:
        raise DiscoveryEmailLookupError("Choose a category.")
    if kind == "discovery":
        lead_category_sql = _lead_category_sql(conn)
        row = conn.execute(
            "SELECT name FROM discovery_categories WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1",
            [raw_identifier],
        ).fetchone()
        if not row:
            raise DiscoveryEmailLookupError("Discovery category was not found.")
        category_name = _clean(row[0])
        topic_gate_sql = ""
        if category_name.casefold() == MENOPAUSE_DISCOVERY_CATEGORY.casefold():
            topic_gate_sql = (
                " AND (COALESCE(d.category_topic_admin_override, FALSE) IS TRUE OR ("
                "COALESCE(d.category_topic_status, '')='kept'"
                " AND COALESCE(d.primary_focus, '')=?))"
            )
        return (
            f"""
            SELECT d.id, d.youtube_channel_id, d.channel_title, d.subscriber_count,
                   NULL::BIGINT AS niche_rank, d.creator_email, d.email_validation,
                   d.icp_fit, d.status, d.is_blocklisted, d.manual_email_lookup_status,
                   d.channel_description, d.longform_last_60d, d.shorts_last_15d,
                   d.sweetspot_score, d.best_source_video_minutes, d.raw_json
            FROM discovery_leads d
            WHERE (
                lower({lead_category_sql}) = lower(?)
               OR EXISTS (
                    SELECT 1
                    FROM keyword_queue q
                    WHERE CAST(q.category_id AS VARCHAR)=CAST(? AS VARCHAR)
                      AND lower(q.keyword)=lower(COALESCE(d.matched_keyword,''))
               )
            ){topic_gate_sql}
            """,
            [category_name, raw_identifier]
            + ([MENOPAUSE_PRIMARY_FOCUS] if topic_gate_sql else []),
            {"key": category_key, "label": category_name, "group": "Discovery"},
        )

    niche = conn.execute(
        "SELECT id, name FROM niches WHERE slug=? LIMIT 1", [raw_identifier]
    ).fetchone()
    if not niche:
        raise DiscoveryEmailLookupError("Niche was not found.")
    return (
        """
        WITH latest AS (
            SELECT MAX(snapshot_date) AS snapshot_date
            FROM niche_channels WHERE niche_id=?
        ), ranked AS (
            SELECT nc.youtube_channel_id,
                   ROW_NUMBER() OVER (
                       ORDER BY nc.subscriber_count DESC NULLS LAST, lower(nc.title), nc.youtube_channel_id
                   ) AS niche_rank
            FROM niche_channels nc
            JOIN latest ON latest.snapshot_date=nc.snapshot_date
            WHERE nc.niche_id=?
              AND lower(COALESCE(CAST(nc.in_niche AS VARCHAR), 'true'))
                    IN ('true', 't', '1', 'yes')
              AND COALESCE(nc.admin_exclude, FALSE) IS FALSE
        )
        SELECT d.id, d.youtube_channel_id, d.channel_title, d.subscriber_count,
               ranked.niche_rank, d.creator_email, d.email_validation,
               d.icp_fit, d.status, d.is_blocklisted, d.manual_email_lookup_status,
               d.channel_description, d.longform_last_60d, d.shorts_last_15d,
               d.sweetspot_score, d.best_source_video_minutes, d.raw_json
        FROM ranked
        JOIN discovery_leads d ON d.youtube_channel_id=ranked.youtube_channel_id
        """,
        [niche[0], niche[0]],
        {"key": category_key, "label": _clean(niche[1]), "group": "Your Niche"},
    )


def _channel_exclusions(
    conn, *, channel_id: str, subscriber_count: Any, current_email: str, discovery_name: str
) -> list[str]:
    reasons: list[str] = []
    try:
        if int(subscriber_count or 0) > OUTREACH_MAX_SUBS:
            reasons.append("out_of_scope_size")
    except (TypeError, ValueError):
        pass
    lead_rows = conn.execute(
        """
        SELECT CAST(al.id AS VARCHAR), al.converted_at, al.user_id, al.creator_email, al.creator_name
        FROM autopilot_leads al
        WHERE al.youtube_channel_id=?
        """,
        [channel_id],
    ).fetchall() if table_columns(conn, "autopilot_leads") else []
    for lead in lead_rows:
        lead_id = _clean(lead[0])
        if lead[1] is not None:
            reasons.append("customer")
        if _lead_ever_emailed(conn, lead_id):
            reasons.append("already_emailed")
        test_row = conn.execute(
            f"""
            SELECT 1 FROM autopilot_leads al
            WHERE CAST(al.id AS VARCHAR)=CAST(? AS VARCHAR)
              AND NOT ({outreach_account_filter_sql('al', email_column='creator_email', name_column='creator_name')})
            LIMIT 1
            """,
            [lead_id],
        ).fetchone()
        if test_row:
            reasons.append("test")
        user_id = _clean(lead[2])
        if user_id:
            user = conn.execute(
                """
                SELECT role, subscription_status, stripe_subscription_id
                FROM shorts_users WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1
                """,
                [user_id],
            ).fetchone()
            if user and _clean(user[0]).lower() == "admin":
                reasons.append("test")
            if user and _clean(user[1]).lower() == "active" and _clean(user[2]):
                reasons.append("customer")
    account_ok = conn.execute(
        f"""
        SELECT 1
        FROM (SELECT ? AS creator_email, ? AS creator_name) candidate
        WHERE {outreach_account_filter_sql('candidate', email_column='creator_email', name_column='creator_name')}
        """,
        [current_email, discovery_name],
    ).fetchone()
    if not account_ok:
        reasons.append("test")
    if current_email and is_recipient_declined(conn, current_email):
        reasons.append("dnc")
    if table_columns(conn, COHORT_TABLE):
        cohort_rows = conn.execute(
            f"SELECT exclusion_reasons FROM {COHORT_TABLE} WHERE youtube_channel_id=?",
            [channel_id],
        ).fetchall()
        for cohort_row in cohort_rows:
            raw = cohort_row[0]
            values = raw if isinstance(raw, list) else []
            if not values and raw:
                try:
                    import json
                    values = json.loads(str(raw))
                except Exception:
                    values = []
            for reason in values:
                if _clean(reason) in {
                    "paying_customer", "internal_test", "declined_dnc", "already_emailed",
                    "out_of_scope_size", "signed_up", "unsubscribed", "active_followup",
                }:
                    reasons.append(_clean(reason))
    return list(dict.fromkeys(reasons))


def _is_outreach_account(current_email: str, discovery_name: str) -> bool:
    email = _clean(current_email).lower()
    name = _clean(discovery_name).lower()
    return (
        not any(email.endswith(f"@{domain}") for domain in OUTREACH_TEST_DOMAINS)
        and not name.startswith("test")
        and " test" not in name
        and not email.startswith("test")
        and "+test@" not in email
    )


def _load_exclusion_context(conn) -> dict[str, Any]:
    """Bulk-load the same exclusion facts used by the per-channel checker."""
    context: dict[str, Any] = {
        "autopilot_by_channel": {},
        "emailed_lead_ids": set(),
        "declined_emails": set(),
        "cohort_by_channel": {},
    }
    if table_columns(conn, "autopilot_leads"):
        has_users = bool(table_columns(conn, "shorts_users"))
        user_columns = (
            "su.role, su.subscription_status, su.stripe_subscription_id"
            if has_users else "NULL, NULL, NULL"
        )
        user_join = (
            "LEFT JOIN shorts_users su ON CAST(su.id AS VARCHAR)=CAST(al.user_id AS VARCHAR)"
            if has_users else ""
        )
        rows = conn.execute(
            f"""
            SELECT CAST(al.id AS VARCHAR), al.youtube_channel_id, al.converted_at,
                   al.creator_email, al.creator_name, {user_columns}
            FROM autopilot_leads al
            {user_join}
            """
        ).fetchall()
        for row in rows:
            context["autopilot_by_channel"].setdefault(_clean(row[1]), []).append(row)

    share_columns = table_columns(conn, "short_share_links")
    if (
        {"autopilot_lead_id"}.issubset(share_columns)
        and table_columns(conn, "outreach_scheduled_emails")
    ):
        rows = conn.execute(
            """
            SELECT DISTINCT CAST(sl.autopilot_lead_id AS VARCHAR)
            FROM short_share_links sl
            LEFT JOIN outreach_scheduled_emails ose ON ose.share_link_id=sl.id
            WHERE sl.autopilot_lead_id IS NOT NULL
              AND (
                  sl.emailed_at IS NOT NULL
                  OR COALESCE(sl.first_email_provider_message_id,'')<>''
                  OR sl.followup_sent_at IS NOT NULL
                  OR COALESCE(sl.followup_provider_message_id,'')<>''
                  OR lower(COALESCE(ose.status,''))='sent'
                  OR ose.sent_at IS NOT NULL
                  OR COALESCE(ose.provider_message_id,'')<>''
              )
            """
        ).fetchall()
        context["emailed_lead_ids"] = {_clean(row[0]) for row in rows if _clean(row[0])}
    if {"recipient_email", "declined"}.issubset(share_columns):
        rows = conn.execute(
            """
            SELECT DISTINCT lower(trim(COALESCE(recipient_email,'')))
            FROM short_share_links
            WHERE COALESCE(declined, FALSE) IS TRUE
            """
        ).fetchall()
        context["declined_emails"] = {_clean(row[0]) for row in rows if _clean(row[0])}
    if table_columns(conn, COHORT_TABLE):
        rows = conn.execute(
            f"SELECT youtube_channel_id, exclusion_reasons FROM {COHORT_TABLE}"
        ).fetchall()
        for row in rows:
            context["cohort_by_channel"].setdefault(_clean(row[0]), []).append(row[1])
    return context


def _channel_exclusions_from_context(
    context: dict[str, Any],
    *,
    channel_id: str,
    subscriber_count: Any,
    current_email: str,
    discovery_name: str,
) -> list[str]:
    reasons: list[str] = []
    try:
        if int(subscriber_count or 0) > OUTREACH_MAX_SUBS:
            reasons.append("out_of_scope_size")
    except (TypeError, ValueError):
        pass
    for lead in context["autopilot_by_channel"].get(channel_id, []):
        lead_id = _clean(lead[0])
        if lead[2] is not None:
            reasons.append("customer")
        if lead_id in context["emailed_lead_ids"]:
            reasons.append("already_emailed")
        if not _is_outreach_account(_clean(lead[3]), _clean(lead[4])):
            reasons.append("test")
        if _clean(lead[5]).lower() == "admin":
            reasons.append("test")
        if _clean(lead[6]).lower() == "active" and _clean(lead[7]):
            reasons.append("customer")
    if not _is_outreach_account(current_email, discovery_name):
        reasons.append("test")
    if _clean(current_email).lower() in context["declined_emails"]:
        reasons.append("dnc")
    for raw in context["cohort_by_channel"].get(channel_id, []):
        values = raw if isinstance(raw, list) else []
        if not values and raw:
            try:
                import json
                values = json.loads(str(raw))
            except Exception:
                values = []
        for reason in values:
            if _clean(reason) in {
                "paying_customer", "internal_test", "declined_dnc", "already_emailed",
                "out_of_scope_size", "signed_up", "unsubscribed", "active_followup",
            }:
                reasons.append(_clean(reason))
    return list(dict.fromkeys(reasons))


def _verified(email: Any, validation: Any) -> bool:
    return bool(_clean(email)) and _clean(validation).lower() in VALID_EMAIL_STATES


def _all_category_membership_rows(conn) -> list[Any]:
    """Return every active category membership in one query."""
    lead_columns = table_columns(conn, "discovery_leads")
    lead_category_sql = _lead_category_sql(conn)
    content_category_fallback = (
        "COALESCE(NULLIF(d.content_category, ''), '') = ''"
        if "content_category" in lead_columns else "TRUE"
    )
    def lead_field(name: str, fallback: str = "NULL") -> str:
        return f"d.{name}" if name in lead_columns else fallback
    return conn.execute(
        f"""
        WITH active_discovery_categories AS MATERIALIZED (
            SELECT id, name
            FROM discovery_categories
            WHERE COALESCE(status, 'active') NOT IN ('excluded', 'dropped')
        ),
        discovery_memberships AS MATERIALIZED (
            SELECT dc.id AS category_id, dc.name AS category_name, d.id AS lead_id
            FROM active_discovery_categories dc
            JOIN discovery_leads d
              ON lower({lead_category_sql})
                 = lower(dc.name)
            UNION
            SELECT dc.id AS category_id, dc.name AS category_name, d.id AS lead_id
            FROM active_discovery_categories dc
            JOIN keyword_queue q ON q.category_id=dc.id
            JOIN discovery_leads d
              ON lower(COALESCE(d.matched_keyword,''))=lower(q.keyword)
             AND {content_category_fallback}
        ),
        latest_niche AS MATERIALIZED (
            SELECT n.id, n.slug, n.name, MAX(nc.snapshot_date) AS snapshot_date
            FROM niches n
            JOIN niche_channels nc ON nc.niche_id=n.id
            WHERE COALESCE(n.status, 'active')='active'
            GROUP BY n.id, n.slug, n.name
        ),
        niche_memberships AS MATERIALIZED (
            SELECT ln.slug, ln.name, d.id AS lead_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY ln.id
                       ORDER BY nc.subscriber_count DESC NULLS LAST, lower(nc.title), nc.youtube_channel_id
                   ) AS niche_rank
            FROM latest_niche ln
            JOIN niche_channels nc
              ON nc.niche_id=ln.id AND nc.snapshot_date=ln.snapshot_date
            JOIN discovery_leads d ON d.youtube_channel_id=nc.youtube_channel_id
            WHERE lower(COALESCE(CAST(nc.in_niche AS VARCHAR), 'true'))
                    IN ('true', 't', '1', 'yes')
              AND COALESCE(nc.admin_exclude, FALSE) IS FALSE
        ),
        memberships AS (
            SELECT 'discovery:' || CAST(dm.category_id AS VARCHAR) AS category_key,
                   dm.category_name AS category_label, 'Discovery' AS category_group,
                   dm.lead_id, NULL::BIGINT AS niche_rank
            FROM discovery_memberships dm
            UNION ALL
            SELECT 'niche:' || nm.slug, nm.name, 'Your Niche', nm.lead_id, nm.niche_rank
            FROM niche_memberships nm
        )
        SELECT m.category_key, m.category_label, m.category_group,
               d.id, d.youtube_channel_id, d.channel_title, d.subscriber_count,
               m.niche_rank, d.creator_email, d.email_validation,
               d.icp_fit, d.status, d.is_blocklisted, d.manual_email_lookup_status,
               d.channel_description, d.longform_last_60d, d.shorts_last_15d,
               d.sweetspot_score, d.best_source_video_minutes, d.raw_json,
               {lead_field('website')}, {lead_field('face_check_verdict')},
               {lead_field('email_source')}, {lead_field('enrichment_attempted_at')},
               {lead_field('email_enrichment_error')}, {lead_field('hunter_status')},
               {lead_field('hunter_candidate_email')}, {lead_field('hunter_confidence')},
               {lead_field('hunter_verification')}
        FROM memberships m
        JOIN discovery_leads d ON d.id=m.lead_id
        WHERE m.category_group<>'Discovery'
           OR lower(m.category_label)<>lower(?)
           OR COALESCE(d.category_topic_admin_override, FALSE) IS TRUE
           OR (COALESCE(d.category_topic_status, '')='kept'
               AND COALESCE(d.primary_focus, '')=?)
        """,
        [MENOPAUSE_DISCOVERY_CATEGORY, MENOPAUSE_PRIMARY_FOCUS],
    ).fetchall()


def _lookup_row_state(
    row: Any,
    *,
    offset: int,
    exclusion_context: dict[str, Any],
    exclusion_cache: dict[tuple[str, int, str, str], list[str]],
) -> tuple[bool, bool, str, list[str]]:
    channel_id = _clean(row[offset + 1])
    channel_name = _clean(row[offset + 2]) or channel_id
    exclusion_key = (
        channel_id,
        int(row[offset + 3] or 0),
        _clean(row[offset + 5]).lower(),
        channel_name,
    )
    exclusions = exclusion_cache.get(exclusion_key)
    if exclusions is None:
        exclusions = _channel_exclusions_from_context(
            exclusion_context,
            channel_id=channel_id,
            subscriber_count=row[offset + 3],
            current_email=exclusion_key[2],
            discovery_name=channel_name,
        )
        exclusion_cache[exclusion_key] = exclusions
    in_scope = not exclusions and not bool(row[offset + 9]) and _clean(row[offset + 8]).lower() not in {
        "dismissed", "already_lead", "converted", "archived",
    }
    return in_scope, _verified(row[offset + 5], row[offset + 6]), _clean(row[offset + 10]).lower(), exclusions


def _email_lookup_aggregate_rows(conn) -> list[Any]:
    cohort_reasons = (
        "paying_customer", "internal_test", "declined_dnc", "already_emailed",
        "out_of_scope_size", "signed_up", "unsubscribed", "active_followup",
    )
    cohort_predicate = " OR ".join(
        "lower(CAST(c.exclusion_reasons AS VARCHAR)) LIKE " + f"'%%{reason}%%'"
        for reason in cohort_reasons
    )
    lead_columns = table_columns(conn, "discovery_leads")
    lead_category_sql = _lead_category_sql(conn)
    content_category_fallback = (
        "COALESCE(NULLIF(d.content_category, ''), '') = ''"
        if "content_category" in lead_columns else "TRUE"
    )
    return conn.execute(
        f"""
        WITH active_discovery_categories AS MATERIALIZED (
            SELECT id, name FROM discovery_categories
            WHERE COALESCE(status, 'active') NOT IN ('excluded', 'dropped')
        ),
        discovery_memberships AS MATERIALIZED (
            SELECT dc.id AS category_id, dc.name AS category_name, d.id AS lead_id
            FROM active_discovery_categories dc
            JOIN discovery_leads d
              ON lower({lead_category_sql})=lower(dc.name)
            UNION
            SELECT dc.id, dc.name, d.id
            FROM active_discovery_categories dc
            JOIN keyword_queue q ON q.category_id=dc.id
            JOIN discovery_leads d ON lower(COALESCE(d.matched_keyword,''))=lower(q.keyword)
                                  AND {content_category_fallback}
        ),
        latest_niche AS MATERIALIZED (
            SELECT n.id, n.slug, n.name, MAX(nc.snapshot_date) AS snapshot_date
            FROM niches n JOIN niche_channels nc ON nc.niche_id=n.id
            WHERE COALESCE(n.status, 'active')='active'
            GROUP BY n.id, n.slug, n.name
        ),
        memberships AS MATERIALIZED (
            SELECT 'discovery:' || CAST(dm.category_id AS VARCHAR) AS category_key,
                   dm.category_name AS category_label, 'Discovery' AS category_group, dm.lead_id
            FROM discovery_memberships dm
            UNION ALL
            SELECT 'niche:' || ln.slug, ln.name, 'Your Niche', d.id
            FROM latest_niche ln
            JOIN niche_channels nc ON nc.niche_id=ln.id AND nc.snapshot_date=ln.snapshot_date
            JOIN discovery_leads d ON d.youtube_channel_id=nc.youtube_channel_id
            WHERE lower(COALESCE(CAST(nc.in_niche AS VARCHAR), 'true')) IN ('true','t','1','yes')
              AND COALESCE(nc.admin_exclude,FALSE) IS FALSE
        ),
        emailed_channels AS MATERIALIZED (
            SELECT DISTINCT al.youtube_channel_id
            FROM autopilot_leads al
            JOIN short_share_links sl ON CAST(sl.autopilot_lead_id AS VARCHAR)=CAST(al.id AS VARCHAR)
            LEFT JOIN outreach_scheduled_emails ose ON ose.share_link_id=sl.id
            WHERE sl.emailed_at IS NOT NULL
               OR COALESCE(sl.first_email_provider_message_id,'')<>''
               OR sl.followup_sent_at IS NOT NULL
               OR COALESCE(sl.followup_provider_message_id,'')<>''
               OR lower(COALESCE(ose.status,''))='sent'
               OR ose.sent_at IS NOT NULL
               OR COALESCE(ose.provider_message_id,'')<>''
        ),
        eligible AS MATERIALIZED (
            SELECT d.id,
                   COALESCE(d.creator_email,'')<>''
                     AND lower(COALESCE(d.email_validation,'')) IN ('valid','verified','deliverable','safe','accept_all','mx_valid') AS verified
            FROM discovery_leads d
            WHERE COALESCE(d.subscriber_count,0) BETWEEN 1000 AND {OUTREACH_MAX_SUBS}
              AND COALESCE(d.is_blocklisted,FALSE) IS FALSE
              AND lower(COALESCE(d.status,'')) NOT IN ('dismissed','already_lead','converted','archived')
              AND ({outreach_account_filter_sql('d', email_column='creator_email', name_column='channel_title')})
              AND NOT EXISTS (
                  SELECT 1 FROM autopilot_leads al
                  LEFT JOIN shorts_users su ON CAST(su.id AS VARCHAR)=CAST(al.user_id AS VARCHAR)
                  WHERE al.youtube_channel_id=d.youtube_channel_id
                    AND (
                        al.converted_at IS NOT NULL
                        OR EXISTS (SELECT 1 FROM emailed_channels ec WHERE ec.youtube_channel_id=d.youtube_channel_id)
                        OR NOT ({outreach_account_filter_sql('al', email_column='creator_email', name_column='creator_name')})
                        OR lower(COALESCE(su.role,''))='admin'
                        OR (lower(COALESCE(su.subscription_status,''))='active' AND COALESCE(su.stripe_subscription_id,'')<>'')
                    )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM short_share_links sl
                  WHERE lower(trim(COALESCE(sl.recipient_email,'')))=lower(trim(COALESCE(d.creator_email,'')))
                    AND COALESCE(sl.declined,FALSE) IS TRUE
              )
              AND NOT EXISTS (
                  SELECT 1 FROM {COHORT_TABLE} c
                  WHERE c.youtube_channel_id=d.youtube_channel_id
                    AND ({cohort_predicate})
              )
        )
        SELECT m.category_key, m.category_label, m.category_group,
               COUNT(DISTINCT d.youtube_channel_id) FILTER (
                   WHERE EXISTS (SELECT 1 FROM emailed_channels ec WHERE ec.youtube_channel_id=d.youtube_channel_id)
               ) AS emailed,
               COUNT(*) FILTER (WHERE e.id IS NOT NULL AND e.verified IS TRUE AND d.icp_fit IS TRUE) AS ready,
               COUNT(*) FILTER (
                   WHERE e.id IS NOT NULL AND e.verified IS FALSE AND d.icp_fit IS NOT FALSE
                     AND COALESCE(d.manual_email_lookup_status,'')<>'no_email_manual'
               ) AS waiting,
               COUNT(*) FILTER (WHERE d.manual_email_lookup_status='no_email_manual') AS not_found
        FROM memberships m
        JOIN discovery_leads d ON d.id=m.lead_id
        LEFT JOIN eligible e ON e.id=d.id
        WHERE m.category_group<>'Discovery'
           OR lower(m.category_label)<>lower(?)
           OR COALESCE(d.category_topic_admin_override,FALSE) IS TRUE
           OR (COALESCE(d.category_topic_status,'')='kept' AND COALESCE(d.primary_focus,'')=?)
        GROUP BY m.category_key, m.category_label, m.category_group
        """,
        [MENOPAUSE_DISCOVERY_CATEGORY, MENOPAUSE_PRIMARY_FOCUS],
    ).fetchall()


def _compute_email_lookup_dashboard(conn) -> dict[str, Any]:
    """Compute the exact legacy category counts from one membership query."""
    require_email_lookup_schema(conn)
    categories = list_email_lookup_categories(conn)
    summary = {
        option["key"]: {
            "category": option,
            "counters": {"emailed": 0, "ready": 0, "waiting": 0, "not_found": 0},
            "emailed_channel_ids": set(),
        }
        for option in categories
    }
    context = _load_exclusion_context(conn)
    exclusion_cache: dict[tuple[str, int, str, str], list[str]] = {}
    all_waiting_rows: list[dict[str, Any]] = []
    for row in _all_category_membership_rows(conn):
        def optional(index: int, fallback: Any = None) -> Any:
            return row[index] if len(row) > index else fallback

        item = summary.get(_clean(row[0]))
        if not item:
            continue
        in_scope, verified, lookup_status, exclusions = _lookup_row_state(
            row, offset=3, exclusion_context=context, exclusion_cache=exclusion_cache
        )
        if "already_emailed" in exclusions:
            item["emailed_channel_ids"].add(_clean(row[4]))
        if in_scope and verified and row[10] is True:
            item["counters"]["ready"] += 1
        if lookup_status == "no_email_manual":
            item["counters"]["not_found"] += 1
        if in_scope and not verified and row[10] is not False and lookup_status != "no_email_manual":
            item["counters"]["waiting"] += 1
            all_waiting_rows.append(
                {
                    "lead_id": _clean(row[3]),
                    "channel_id": _clean(row[4]),
                    "channel_name": _clean(row[5]) or _clean(row[4]),
                    "subscriber_count": int(row[6] or 0),
                    "rank": int(row[7]) if row[7] is not None else None,
                    "longform_last_60d": int(row[15] or 0),
                    "sweetspot_score": int(row[17] or 0),
                    "category_key": _clean(row[0]),
                    "category_label": _clean(row[1]),
                    "face_check_verdict": _clean(row[21]) or "face_unsure",
                    "links": _lookup_links(_clean(row[4]), row[20], row[19], row[14]),
                    "email_source": _clean(optional(22)),
                    "automatic_lookup_status": _automatic_lookup_status(
                        attempted_at=optional(23), error=optional(24), hunter_status=optional(25)
                    ),
                    "hunter_candidate_email": _clean(optional(26)),
                    "hunter_confidence": int(optional(27, 0) or 0),
                    "hunter_verification": _clean(optional(28)),
                }
            )

    menopause_ids = _related_menopause_emailed_channel_ids(conn)
    totals = {"emailed": 0, "ready": 0, "waiting": 0, "not_found": 0}
    rows: list[dict[str, Any]] = []
    for item in summary.values():
        if item["category"]["label"].casefold() == MENOPAUSE_DISCOVERY_CATEGORY.casefold():
            item["emailed_channel_ids"].update(menopause_ids)
            item["counters"]["emailed_target"] = MENOPAUSE_EMAIL_TARGET
        item["counters"]["emailed"] = len(item.pop("emailed_channel_ids"))
        for key in totals:
            totals[key] += int(item["counters"][key])
        rows.append(item)
    rows.sort(
        key=lambda item: (
            int(item["counters"]["waiting"]) == 0,
            -int(item["counters"]["waiting"]),
            item["category"]["label"].casefold(),
        )
    )
    pt_today = datetime.now(PT).date()
    start_utc = datetime.combine(pt_today, time.min, PT).astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = (datetime.combine(pt_today, time.min, PT) + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    source_filter = (
        "AND COALESCE(manual_email_lookup_source, 'youtube_about')='youtube_about'"
        if "manual_email_lookup_source" in table_columns(conn, "discovery_leads") else ""
    )
    reveal_row = conn.execute(
        f"""
        SELECT COUNT(*) FROM discovery_leads
        WHERE manual_email_lookup_status='saved'
          AND manual_email_lookup_at>=? AND manual_email_lookup_at<?
          {source_filter}
        """,
        [start_utc, end_utc],
    ).fetchone()
    result = {
        "rows": rows,
        "totals": totals,
        "youtube_reveals_today": int((reveal_row or [0])[0] or 0),
        "youtube_reveal_limit": 5,
        "all_rows": all_waiting_rows,
        "hunter_usage": hunter_usage_status(conn),
    }
    return result


def refresh_email_lookup_dashboard_cache(conn) -> dict[str, Any]:
    result = _compute_email_lookup_dashboard(conn)
    if table_columns(conn, "discovery_email_lookup_summary_cache"):
        payload = json.dumps(result, separators=(",", ":"))
        payload_sql = "CAST(? AS JSONB)" if getattr(conn, "backend_name", "") == "postgres" else "?"
        conn.execute(
            f"""
            INSERT INTO discovery_email_lookup_summary_cache (id, payload, refreshed_at)
            VALUES (1, {payload_sql}, CURRENT_TIMESTAMP)
            ON CONFLICT (id) DO UPDATE
            SET payload=EXCLUDED.payload, refreshed_at=CURRENT_TIMESTAMP
            """,
            [payload],
        )
    return result


def load_email_lookup_dashboard(conn, *, max_age_seconds: int = 300) -> dict[str, Any]:
    """Load the shared summary cache; stale data is served while it refreshes."""
    if table_columns(conn, "discovery_email_lookup_summary_cache"):
        row = conn.execute(
            "SELECT payload, refreshed_at FROM discovery_email_lookup_summary_cache WHERE id=1"
        ).fetchone()
        if row and row[0]:
            payload = row[0] if isinstance(row[0], dict) else json.loads(str(row[0]))
            refreshed_at = row[1]
            if refreshed_at and getattr(refreshed_at, "tzinfo", None) is not None:
                refreshed_at = refreshed_at.astimezone(timezone.utc).replace(tzinfo=None)
            age = (datetime.now(timezone.utc).replace(tzinfo=None) - refreshed_at).total_seconds() if refreshed_at else max_age_seconds + 1
            payload["_cache_stale"] = age > max_age_seconds
            return payload
    result = _compute_email_lookup_dashboard(conn)
    result["_cache_stale"] = True
    return result


def _raw_urls(value: Any) -> list[str]:
    values: list[str] = []
    if isinstance(value, dict):
        for nested in value.values():
            values.extend(_raw_urls(nested))
    elif isinstance(value, list):
        for nested in value:
            values.extend(_raw_urls(nested))
    elif isinstance(value, str):
        values.extend(URL_RE.findall(value))
    return values


def _lookup_links(channel_id: str, website: Any, raw_json: Any, description: Any) -> dict[str, str]:
    links = {"youtube_about": f"https://www.youtube.com/channel/{channel_id}/about"}
    candidates = [_clean(website), *_raw_urls(raw_json), *_raw_urls(_clean(description))]
    for url in candidates:
        clean_url = url.rstrip(".,;:")
        lowered = clean_url.lower()
        if "instagram.com/" in lowered and "instagram" not in links:
            links["instagram"] = clean_url
        elif "linkedin.com/" in lowered and "linkedin" not in links:
            links["linkedin"] = clean_url
        elif lowered.startswith(("http://", "https://")) and "website" not in links:
            links["website"] = clean_url
    return links


def _automatic_lookup_status(*, attempted_at: Any, error: Any, hunter_status: Any) -> str:
    hunter = _clean(hunter_status).lower()
    enrichment_error = _clean(error).lower()
    if hunter == "limit_reached" or enrichment_error == "hunter_limit_reached":
        return "Hunter limit reached"
    if hunter == "unverified" or enrichment_error == "hunter_unverified":
        return "Hunter: unverified"
    if hunter == "error":
        return "Hunter: error"
    if attempted_at is not None or enrichment_error:
        return "Auto: not found"
    return "Never tried"


def load_email_lookup_page(
    conn,
    category_key: str,
    *,
    talks_to_camera: bool = True,
    min_subscribers: bool = True,
    active_longform: bool = True,
    sort_by: str = "best_fit",
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    require_email_lookup_schema(conn)
    categories = list_email_lookup_categories(conn)
    category_map = {item["key"]: item for item in categories}
    waiting: list[dict[str, Any]] = []

    if category_key == "all":
        dashboard = load_email_lookup_dashboard(conn)
        waiting = [dict(row) for row in dashboard.get("all_rows") or []]
        category = {"key": "all", "label": "All categories", "group": "All"}
    else:
        if category_key not in category_map:
            raise DiscoveryEmailLookupError("Choose a category.")
        context = _load_exclusion_context(conn)
        cache: dict[tuple[str, int, str, str], list[str]] = {}
        base_sql, params, category = _category_base_sql(conn, category_key)
        mapped_rows = [(category_key, category["label"], row) for row in conn.execute(base_sql, params).fetchall()]
        for row_category_key, category_label, row in mapped_rows:
            in_scope, verified, lookup_status, _exclusions = _lookup_row_state(
                row, offset=0, exclusion_context=context, exclusion_cache=cache
            )
            if not in_scope or verified or row[7] is False or lookup_status == "no_email_manual":
                continue
            waiting.append(
                {
                    "lead_id": _clean(row[0]),
                    "channel_id": _clean(row[1]),
                    "channel_name": _clean(row[2]) or _clean(row[1]),
                    "subscriber_count": int(row[3] or 0),
                    "rank": int(row[4]) if row[4] is not None else None,
                    "longform_last_60d": int(row[12] or 0),
                    "sweetspot_score": int(row[14] or 0),
                    "category_key": row_category_key,
                    "category_label": category_label,
                }
            )

        lead_ids = list(dict.fromkeys(item["lead_id"] for item in waiting))
        details: dict[str, Any] = {}
        if lead_ids:
            placeholders = ",".join("?" for _ in lead_ids)
            lead_columns = table_columns(conn, "discovery_leads")
            def detail_field(name: str, fallback: str = "NULL") -> str:
                return name if name in lead_columns else fallback
            for row in conn.execute(
                f"""
                SELECT CAST(id AS VARCHAR), channel_url, website, face_check_verdict,
                       channel_description, raw_json,
                       {detail_field('email_source')}, {detail_field('enrichment_attempted_at')},
                       {detail_field('email_enrichment_error')}, {detail_field('hunter_status')},
                       {detail_field('hunter_candidate_email')}, {detail_field('hunter_confidence')},
                       {detail_field('hunter_verification')}
                FROM discovery_leads WHERE CAST(id AS VARCHAR) IN ({placeholders})
                """,
                lead_ids,
            ).fetchall():
                details[_clean(row[0])] = row
        for item in waiting:
            detail = details.get(
                item["lead_id"],
                (None, "", "", "", "", {}, "", None, "", "", "", 0, ""),
            )
            item["face_check_verdict"] = _clean(detail[3]) or "face_unsure"
            item["links"] = _lookup_links(item["channel_id"], detail[2], detail[5], detail[4])
            item["email_source"] = _clean(detail[6])
            item["automatic_lookup_status"] = _automatic_lookup_status(
                attempted_at=detail[7], error=detail[8], hunter_status=detail[9]
            )
            item["hunter_candidate_email"] = _clean(detail[10])
            item["hunter_confidence"] = int(detail[11] or 0)
            item["hunter_verification"] = _clean(detail[12])

    if talks_to_camera:
        waiting = [item for item in waiting if item["face_check_verdict"] == "face_pass"]
    if min_subscribers:
        waiting = [item for item in waiting if item["subscriber_count"] >= 1_000]
    if active_longform:
        waiting = [item for item in waiting if item["longform_last_60d"] >= 2]
    if sort_by == "subscribers":
        waiting.sort(key=lambda item: (-item["subscriber_count"], item["channel_name"].casefold()))
    else:
        waiting.sort(
            key=lambda item: (
                item["rank"] is None,
                item["rank"] if item["rank"] is not None else 10**9,
                -item["sweetspot_score"],
                -item["subscriber_count"],
                item["channel_name"].casefold(),
            )
        )
    total = len(waiting)
    page = max(1, page)
    per_page = max(1, min(100, per_page))
    start = (page - 1) * per_page
    return {
        "category": category,
        "rows": waiting[start:start + per_page],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": max(1, (total + per_page - 1) // per_page),
    }


def _related_menopause_emailed_channel_ids(conn) -> set[str]:
    required_tables = {
        "autopilot_leads", "short_share_links", "outreach_scheduled_emails",
        COHORT_TABLE, "discovery_leads", "keyword_queue", "discovery_categories",
    }
    if any(not table_columns(conn, table) for table in required_tables):
        return set()
    placeholders = ",".join("?" for _ in MENOPAUSE_RELATED_DISCOVERY_CATEGORIES)
    lead_category_sql = _lead_category_sql(conn)
    rows = conn.execute(
        f"""
        WITH related_channels AS (
            SELECT DISTINCT youtube_channel_id
            FROM {COHORT_TABLE}
            WHERE niche_slug='menopause_hormones'
            UNION
            SELECT DISTINCT d.youtube_channel_id
            FROM discovery_leads d
            WHERE lower({lead_category_sql}) IN ({placeholders})
               OR EXISTS (
                    SELECT 1
                    FROM keyword_queue q
                    JOIN discovery_categories dc ON dc.id=q.category_id
                    WHERE lower(q.keyword)=lower(COALESCE(d.matched_keyword,''))
                      AND lower(dc.name) IN ({placeholders})
               )
        )
        SELECT DISTINCT rc.youtube_channel_id
        FROM related_channels rc
        JOIN autopilot_leads al ON al.youtube_channel_id=rc.youtube_channel_id
        JOIN short_share_links sl
          ON CAST(sl.autopilot_lead_id AS VARCHAR)=CAST(al.id AS VARCHAR)
        LEFT JOIN outreach_scheduled_emails ose ON ose.share_link_id=sl.id
        WHERE sl.emailed_at IS NOT NULL
           OR COALESCE(sl.first_email_provider_message_id,'')<>''
           OR sl.followup_sent_at IS NOT NULL
           OR COALESCE(sl.followup_provider_message_id,'')<>''
           OR lower(COALESCE(ose.status,''))='sent'
           OR ose.sent_at IS NOT NULL
           OR COALESCE(ose.provider_message_id,'')<>''
        """,
        [category.casefold() for category in MENOPAUSE_RELATED_DISCOVERY_CATEGORIES] * 2,
    ).fetchall()
    return {_clean(row[0]) for row in rows if _clean(row[0])}


def load_email_lookup(
    conn,
    category_key: str,
    *,
    exclusion_cache: dict[tuple[str, int, str, str], list[str]] | None = None,
    exclusion_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_email_lookup_schema(conn)
    base_sql, params, category = _category_base_sql(conn, category_key)
    rows = conn.execute(base_sql, params).fetchall()
    waiting: list[dict[str, Any]] = []
    counters = {"emailed": 0, "ready": 0, "waiting": 0, "not_found": 0}
    emailed_channel_ids: set[str] = set()
    for row in rows:
        lead_id = _clean(row[0])
        channel_id = _clean(row[1])
        channel_name = _clean(row[2]) or channel_id
        exclusion_key = (
            channel_id,
            int(row[3] or 0),
            _clean(row[5]).lower(),
            channel_name,
        )
        exclusions = exclusion_cache.get(exclusion_key) if exclusion_cache is not None else None
        if exclusions is None:
            if exclusion_context is not None:
                exclusions = _channel_exclusions_from_context(
                    exclusion_context,
                    channel_id=channel_id,
                    subscriber_count=row[3],
                    current_email=exclusion_key[2],
                    discovery_name=channel_name,
                )
            else:
                exclusions = _channel_exclusions(
                    conn,
                    channel_id=channel_id,
                    subscriber_count=row[3],
                    current_email=exclusion_key[2],
                    discovery_name=channel_name,
                )
            if exclusion_cache is not None:
                exclusion_cache[exclusion_key] = exclusions
        if any(reason == "already_emailed" for reason in exclusions):
            emailed_channel_ids.add(channel_id)
        is_verified = _verified(row[5], row[6])
        in_scope = not exclusions and not bool(row[9]) and _clean(row[8]).lower() not in {
            "dismissed", "already_lead", "converted", "archived",
        }
        lookup_status = _clean(row[10]).lower()
        if in_scope and is_verified and row[7] is True:
            counters["ready"] += 1
        if lookup_status == "no_email_manual":
            counters["not_found"] += 1
        if in_scope and not is_verified and row[7] is not False and lookup_status != "no_email_manual":
            counters["waiting"] += 1
            waiting.append(
                {
                    "lead_id": lead_id,
                    "channel_id": channel_id,
                    "channel_name": channel_name,
                    "subscriber_count": int(row[3] or 0),
                    "rank": int(row[4]) if row[4] is not None else None,
                }
            )
    if category["label"].casefold() == MENOPAUSE_DISCOVERY_CATEGORY.casefold():
        emailed_channel_ids.update(_related_menopause_emailed_channel_ids(conn))
        counters["emailed_target"] = MENOPAUSE_EMAIL_TARGET
    counters["emailed"] = len(emailed_channel_ids)
    waiting.sort(
        key=lambda item: (
            item["rank"] is None,
            item["rank"] if item["rank"] is not None else 10**9,
            -item["subscriber_count"],
            item["channel_name"].lower(),
        )
    )
    return {"category": category, "counters": counters, "rows": waiting}


def load_email_lookup_overview(
    conn,
    categories: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Load category totals and their exact waiting-row union in one request."""
    category_options = categories if categories is not None else list_email_lookup_categories(conn)
    exclusion_cache: dict[tuple[str, int, str, str], list[str]] = {}
    exclusion_context = _load_exclusion_context(conn)
    lookups: dict[str, dict[str, Any]] = {}
    summary_rows: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []
    total_counters = {"emailed": 0, "ready": 0, "waiting": 0, "not_found": 0}

    for option in category_options:
        result = load_email_lookup(
            conn,
            option["key"],
            exclusion_cache=exclusion_cache,
            exclusion_context=exclusion_context,
        )
        lookups[option["key"]] = result
        counters = result["counters"]
        summary_rows.append({"category": result["category"], "counters": counters})
        for counter_name in total_counters:
            total_counters[counter_name] += int(counters.get(counter_name) or 0)
        for row in result["rows"]:
            all_rows.append(
                {
                    **row,
                    "category_key": result["category"]["key"],
                    "category_label": result["category"]["label"],
                    "category_group": result["category"]["group"],
                }
            )

    summary_rows.sort(
        key=lambda row: (
            -int(row["counters"].get("waiting") or 0),
            row["category"]["label"].casefold(),
        )
    )
    all_rows.sort(
        key=lambda row: (
            row["category_label"].casefold(),
            -row["subscriber_count"],
            row["channel_name"].casefold(),
        )
    )
    return {
        "rows": summary_rows,
        "totals": total_counters,
        "all_rows": all_rows,
        "lookups": lookups,
    }


def save_lookup_email(
    conn,
    *,
    lead_id: str,
    email: str,
    note: str,
    source: str = "youtube_about",
    source_url: str = "",
    classifier: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    require_email_lookup_schema(conn)
    verification = verify_public_email(email)
    if not verification["accepted"]:
        raise DiscoveryEmailLookupError(
            f"Email verification failed: {verification['status'].replace('_', ' ')}."
        )
    row = conn.execute(
        """
        SELECT id, youtube_channel_id, channel_title, channel_description, subscriber_count,
               longform_last_60d, shorts_last_15d, sweetspot_score, best_source_video_minutes,
               raw_json, icp_fit, category
        FROM discovery_leads WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1
        """,
        [_clean(lead_id)],
    ).fetchone()
    if not row:
        raise DiscoveryEmailLookupError("Discovery lead was not found.")
    channel_id = _clean(row[1])
    channel_name = _clean(row[2]) or channel_id
    email_value = _clean(email).lower()
    source_value = _clean(source).lower()
    if source_value not in LOOKUP_SOURCES:
        source_value = "other"
    evidence_url = _clean(source_url) or f"https://www.youtube.com/channel/{channel_id}/about"
    exclusions = _channel_exclusions(
        conn,
        channel_id=channel_id,
        subscriber_count=row[4],
        current_email=email_value,
        discovery_name=channel_name,
    )
    if exclusions:
        raise DiscoveryEmailLookupError("This lead is excluded: " + ", ".join(exclusions))
    icp_fit = row[10]
    icp_reason = ""
    if icp_fit is None and classifier is not None:
        raw_json = row[9] if isinstance(row[9], dict) else {}
        evidence = {
            "channel_title": channel_name,
            "channel_description": _clean(row[3]),
            "subscriber_count": row[4],
            "longform_last_60d": row[5],
            "shorts_last_15d": row[6],
            "sweetspot_score": row[7],
            "best_source_video_minutes": row[8],
            "recent_video_titles": raw_json.get("recent_video_titles") or [],
        }
        result = classifier(_clean(row[11]), evidence) or {}
        icp_fit = result.get("icp_fit")
        icp_reason = _clean(result.get("icp_reason") or result.get("reason"))[:500]
    assignments = [
        "creator_email=?", "email_source='manual_admin'", "email_source_url=?",
        "email_validation=?", "email_validation_scope='mx'", "email_role=?",
        "is_generic_email=?", "email_enrichment_error=NULL", "email_enriched_at=CURRENT_TIMESTAMP",
        "enrichment_attempted_at=CURRENT_TIMESTAMP", "manual_email_lookup_status='saved'",
        "manual_email_lookup_note=?", "manual_email_lookup_at=CURRENT_TIMESTAMP",
    ]
    params: list[Any] = [
        email_value,
        evidence_url,
        verification["status"],
        verification["role"],
        bool(verification["generic"]),
        _clean(note)[:1000],
    ]
    if "manual_email_lookup_source" in table_columns(conn, "discovery_leads"):
        assignments.append("manual_email_lookup_source=?")
        params.append(source_value)
    if icp_fit is not None:
        assignments.extend(["icp_fit=?", "icp_reason=?", "status=?"])
        params.extend([bool(icp_fit), icp_reason, "icp_qualified" if icp_fit else "disqualified"])
    params.append(_clean(lead_id))
    conn.execute(
        f"UPDATE discovery_leads SET {', '.join(assignments)} WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)",
        params,
    )
    if table_columns(conn, "autopilot_leads"):
        conn.execute(
            """
            UPDATE autopilot_leads
            SET creator_email=?, email_source='manual_admin', email_enrichment_error=NULL,
                email_enrichment_attempted_at=CURRENT_TIMESTAMP
            WHERE youtube_channel_id=?
            """,
            [email_value, channel_id],
        )
    if table_columns(conn, COHORT_TABLE):
        cohort_rows = conn.execute(
            f"SELECT DISTINCT niche_slug FROM {COHORT_TABLE} WHERE youtube_channel_id=?",
            [channel_id],
        ).fetchall()
        conn.execute(
            f"""
            UPDATE {COHORT_TABLE}
            SET email_source_type='manual_admin', email_source_url=?, email_note=?,
                email_verification=?, email_validation_scope='mx', email_role=?,
                is_generic_email=?, mx_valid=?, enrichment_status='verified',
                enrichment_attempted_at=CURRENT_TIMESTAMP,
                email_found_at=COALESCE(email_found_at,CURRENT_TIMESTAMP),
                quality_fit=COALESCE(quality_fit,?), quality_reason=COALESCE(NULLIF(quality_reason,''),?),
                updated_at=CURRENT_TIMESTAMP
            WHERE youtube_channel_id=?
            """,
            [
                evidence_url, _clean(note)[:1000],
                verification["status"], verification["role"], bool(verification["generic"]),
                verification["mx_valid"], icp_fit, icp_reason, channel_id,
            ],
        )
        for cohort_row in cohort_rows:
            refresh_exclusions_and_ready(conn, _clean(cohort_row[0]))
    return {"channel_name": channel_name, "ready": bool(icp_fit), "quality_reason": icp_reason}


def mark_lookup_not_found(conn, *, lead_id: str, note: str, source: str = "youtube_about") -> str:
    require_email_lookup_schema(conn)
    row = conn.execute(
        "SELECT channel_title FROM discovery_leads WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1",
        [_clean(lead_id)],
    ).fetchone()
    if not row:
        raise DiscoveryEmailLookupError("Discovery lead was not found.")
    source_assignment = (
        ", manual_email_lookup_source=?"
        if "manual_email_lookup_source" in table_columns(conn, "discovery_leads") else ""
    )
    params: list[Any] = [_clean(note)[:1000]]
    if source_assignment:
        source_value = _clean(source).lower()
        params.append(source_value if source_value in LOOKUP_SOURCES else "other")
    params.append(_clean(lead_id))
    conn.execute(
        f"""
        UPDATE discovery_leads
        SET manual_email_lookup_status='no_email_manual', manual_email_lookup_note=?,
            manual_email_lookup_at=CURRENT_TIMESTAMP{source_assignment}
        WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)
        """,
        params,
    )
    return _clean(row[0]) or "Channel"


def load_discovery_pipeline_summary(conn) -> dict[str, Any]:
    if not table_columns(conn, "discovery_leads"):
        return {
            "status_counts": {}, "totals": {"total": 0, "with_email": 0, "icp_fit": 0, "pending_email_enrichment": 0},
            "ready_to_promote": 0,
        }
    status_counts = {
        _clean(row[0]) or "discovered": int(row[1] or 0)
        for row in conn.execute(
            """
            SELECT COALESCE(status,'discovered'), COUNT(*)
            FROM discovery_leads GROUP BY COALESCE(status,'discovered')
            """
        ).fetchall()
    }
    row = conn.execute(
        """
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE COALESCE(creator_email,'')<>''),
               COUNT(*) FILTER (WHERE icp_fit IS TRUE),
               COUNT(*) FILTER (WHERE status IN ('icp_qualified','email_failed') AND COALESCE(creator_email,'')=''),
               COUNT(*) FILTER (
                   WHERE icp_fit IS TRUE AND COALESCE(creator_email,'')<>''
                     AND (autopilot_lead_id IS NULL OR CAST(autopilot_lead_id AS VARCHAR)='')
                     AND COALESCE(status,'') NOT IN ('already_lead','dismissed')
                     AND COALESCE(is_blocklisted,FALSE) IS FALSE
                     AND NOT EXISTS (
                         SELECT 1 FROM autopilot_leads al
                         WHERE al.youtube_channel_id=discovery_leads.youtube_channel_id
                     )
               )
        FROM discovery_leads
        """
    ).fetchone()
    return {
        "status_counts": status_counts,
        "totals": {
            "total": int(row[0] or 0), "with_email": int(row[1] or 0),
            "icp_fit": int(row[2] or 0), "pending_email_enrichment": int(row[3] or 0),
        },
        "ready_to_promote": int(row[4] or 0),
    }
