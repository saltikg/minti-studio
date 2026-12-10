from __future__ import annotations

from typing import Any, Callable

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
                lower(COALESCE(d.category, d.raw_json->>'category', d.raw_json->>'niche', '')) = lower(?)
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
        if int(subscriber_count or 0) >= 100_000:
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
        if int(subscriber_count or 0) >= 100_000:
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


def _related_menopause_emailed_channel_ids(conn) -> set[str]:
    required_tables = {
        "autopilot_leads", "short_share_links", "outreach_scheduled_emails",
        COHORT_TABLE, "discovery_leads", "keyword_queue", "discovery_categories",
    }
    if any(not table_columns(conn, table) for table in required_tables):
        return set()
    placeholders = ",".join("?" for _ in MENOPAUSE_RELATED_DISCOVERY_CATEGORIES)
    rows = conn.execute(
        f"""
        WITH related_channels AS (
            SELECT DISTINCT youtube_channel_id
            FROM {COHORT_TABLE}
            WHERE niche_slug='menopause_hormones'
            UNION
            SELECT DISTINCT d.youtube_channel_id
            FROM discovery_leads d
            WHERE lower(COALESCE(d.category,'')) IN ({placeholders})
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
        f"https://www.youtube.com/channel/{channel_id}/about",
        verification["status"],
        verification["role"],
        bool(verification["generic"]),
        _clean(note)[:1000],
    ]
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
                f"https://www.youtube.com/channel/{channel_id}/about", _clean(note)[:1000],
                verification["status"], verification["role"], bool(verification["generic"]),
                verification["mx_valid"], icp_fit, icp_reason, channel_id,
            ],
        )
        for cohort_row in cohort_rows:
            refresh_exclusions_and_ready(conn, _clean(cohort_row[0]))
    return {"channel_name": channel_name, "ready": bool(icp_fit), "quality_reason": icp_reason}


def mark_lookup_not_found(conn, *, lead_id: str, note: str) -> str:
    require_email_lookup_schema(conn)
    row = conn.execute(
        "SELECT channel_title FROM discovery_leads WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR) LIMIT 1",
        [_clean(lead_id)],
    ).fetchone()
    if not row:
        raise DiscoveryEmailLookupError("Discovery lead was not found.")
    conn.execute(
        """
        UPDATE discovery_leads
        SET manual_email_lookup_status='no_email_manual', manual_email_lookup_note=?,
            manual_email_lookup_at=CURRENT_TIMESTAMP
        WHERE CAST(id AS VARCHAR)=CAST(? AS VARCHAR)
        """,
        [_clean(note)[:1000], _clean(lead_id)],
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
