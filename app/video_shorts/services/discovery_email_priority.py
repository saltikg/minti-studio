from __future__ import annotations

import re
from typing import Any, Iterable

from app.video_shorts.services.db import table_columns
from app.video_shorts.services.discovery_canonical_categories import ensure_content_category_schema
from app.video_shorts.services.outreach_category_policy import (
    DEFAULT_BLOCKED_CATEGORIES,
    category_is_blocked,
    load_blocked_outreach_categories,
)


TIER_SPRINT = 0
TIER_DOCTOR = 1
TIER_ACTIVE = 2
TIER_EXCLUDED = 99
BLOCKED_ENRICHMENT_ERROR = "enrichment skipped: blocked category"
COMMERCIAL_ENRICHMENT_ERROR = "enrichment skipped: commercial / organization"

HEALTH_CATEGORY_TERMS = (
    "health", "medical", "medicine", "clinical", "clinician", "doctor",
    "psychiatr", "mental_health", "mental health", "therap", "dental",
    "physical therapy", "physical_therapy", "physiotherap", "nutrition",
    "dietitian", "women's health", "women's hormones", "menopause",
    "perimenopause", "ob/gyn", "pregnan", "pain management", "cardiol",
    "endocrin", "diabetes", "thyroid", "urolog", "sleep medicine",
    "geriatr", "longevity", "sports medicine", "blood pressure",
    "cholesterol", "gastro", "orthopedic", "rheumat", "autoimmune",
    "neurolog", "migraine", "brain health", "cancer", "dermatolog",
    "eye health", "kidney health", "liver health", "lung health", "asthma",
    "nurse-practitioner", "nurse practitioner", "obesity", "glp-1", "metabolic", "hormone",
    "functional_integrative_medicine", "functional medicine",
    "integrative medicine", "wound care",
)

HEALTH_CONTEXT_TERMS = HEALTH_CATEGORY_TERMS + (
    "patient", "hospital", "clinic", "wellness", "psychology", "counseling",
    "rehab", "diagnosis", "treatment", "symptom", "chronic", "exercise",
)

DOCTOR_TITLE_RE = re.compile(r"\bdr\.?(?=[\s,|/)-]|$)", re.IGNORECASE)
CLINICIAN_CREDENTIAL_RE = re.compile(
    r"(?:\bM\.?D\.?(?=[\s,|/)-]|$)|\bD\.?O\.?(?=[\s,|/)-]|$)|\bDDS\b|\bDMD\b|"
    r"\bDPT\b|\bND\b|\bNP\b|\bPA-C\b|\bRD\b|\bLCSW\b|\bLMFT\b|\bPsyD\b)"
)
PHD_SIGNAL_RE = re.compile(r"\bph\.?d\.?\b", re.IGNORECASE)


def _clean(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def category_is_health(category: Any) -> bool:
    normalized = _clean(category).replace("-", " ")
    return any(term in normalized for term in HEALTH_CATEGORY_TERMS)


def has_clinician_signal(*values: Any, category: Any = "") -> bool:
    text = " ".join(str(value or "") for value in values)
    if DOCTOR_TITLE_RE.search(text) or CLINICIAN_CREDENTIAL_RE.search(text):
        return True
    context = _clean(" ".join([str(category or ""), text]))
    return bool(PHD_SIGNAL_RE.search(text)) and any(
        term in context for term in HEALTH_CONTEXT_TERMS
    )


def enrichment_tier(
    *,
    category: Any,
    channel_title: Any = "",
    creator_name: Any = "",
    channel_description: Any = "",
    keyword_priority: Any = 0,
    commercial_or_org: Any = False,
    blocked_categories: Iterable[Any] = DEFAULT_BLOCKED_CATEGORIES,
) -> int:
    if commercial_or_org is True:
        return TIER_EXCLUDED
    if category_is_blocked(category, blocked_categories):
        return TIER_EXCLUDED
    try:
        if int(keyword_priority or 0) > 0:
            return TIER_SPRINT
    except (TypeError, ValueError):
        pass
    if category_is_health(category) or has_clinician_signal(
        channel_title,
        creator_name,
        channel_description,
        category=category,
    ):
        return TIER_DOCTOR
    return TIER_ACTIVE


def ensure_enrichment_priority_schema(conn) -> None:
    columns = table_columns(conn, "discovery_leads")
    if "email_enrichment_priority" not in columns:
        conn.execute("ALTER TABLE discovery_leads ADD COLUMN email_enrichment_priority INTEGER")
    if "email_enrichment_excluded" not in columns:
        conn.execute("ALTER TABLE discovery_leads ADD COLUMN email_enrichment_excluded BOOLEAN")


def refresh_enrichment_priorities(conn) -> dict[str, int]:
    ensure_enrichment_priority_schema(conn)
    ensure_content_category_schema(conn)
    blocked = load_blocked_outreach_categories(conn)
    lead_columns = table_columns(conn, "discovery_leads")
    keyword_priorities: dict[str, int] = {}
    if "matched_keyword" in lead_columns and table_columns(conn, "keyword_queue"):
        queue_columns = table_columns(conn, "keyword_queue")
        if {"keyword", "priority", "keyword_group"}.issubset(queue_columns):
            for keyword, priority in conn.execute(
                """
                SELECT keyword, MAX(COALESCE(priority, 0))
                FROM keyword_queue
                WHERE COALESCE(trim(keyword_group), '') <> ''
                  AND COALESCE(priority, 0) > 0
                GROUP BY keyword
                """
            ).fetchall():
                key = _clean(keyword)
                keyword_priorities[key] = max(keyword_priorities.get(key, 0), int(priority or 0))
    matched_keyword_sql = "matched_keyword" if "matched_keyword" in lead_columns else "NULL"
    rows = conn.execute(
        f"""
        SELECT id, COALESCE(NULLIF(content_category, ''), category),
               channel_title, creator_name, channel_description,
               {matched_keyword_sql}, COALESCE(commercial_or_org, false)
        FROM discovery_leads
        WHERE COALESCE(creator_email, '') = ''
          AND status IN ('icp_qualified', 'email_failed', 'email_enriching')
        """
    ).fetchall()
    updates = []
    counts = {"tier_0": 0, "tier_1": 0, "tier_2": 0, "excluded": 0}
    for row in rows:
        keyword_priority = keyword_priorities.get(_clean(row[5]), 0)
        tier = enrichment_tier(
            category=row[1],
            channel_title=row[2],
            creator_name=row[3],
            channel_description=row[4],
            keyword_priority=keyword_priority,
            commercial_or_org=bool(row[6]),
            blocked_categories=blocked,
        )
        label = "excluded" if tier == TIER_EXCLUDED else f"tier_{tier}"
        counts[label] += 1
        excluded = tier == TIER_EXCLUDED
        enrichment_error = COMMERCIAL_ENRICHMENT_ERROR if bool(row[6]) else BLOCKED_ENRICHMENT_ERROR
        updates.append([
            tier,
            excluded,
            excluded,
            enrichment_error,
            BLOCKED_ENRICHMENT_ERROR,
            COMMERCIAL_ENRICHMENT_ERROR,
            row[0],
        ])
    if updates:
        conn.executemany(
            """
            UPDATE discovery_leads
            SET email_enrichment_priority=?, email_enrichment_excluded=?,
                email_enrichment_error=CASE
                    WHEN CAST(? AS BOOLEAN) THEN ?
                    WHEN email_enrichment_error IN (?, ?) THEN NULL
                    ELSE email_enrichment_error
                END
            WHERE id=?
            """,
            updates,
        )
    return counts


def mark_blocked_enrichment(conn, lead_id: Any) -> None:
    """Mark a blocked lead without recording a paid enrichment attempt."""
    ensure_enrichment_priority_schema(conn)
    columns = table_columns(conn, "discovery_leads")
    assignments = [
        "email_enrichment_priority=?",
        "email_enrichment_excluded=?",
    ]
    params: list[Any] = [TIER_EXCLUDED, True]
    if "email_enrichment_error" in columns:
        assignments.append("email_enrichment_error=?")
        params.append(BLOCKED_ENRICHMENT_ERROR)
    conn.execute(
        f"UPDATE discovery_leads SET {', '.join(assignments)} WHERE id=?",
        [*params, lead_id],
    )


def enrichment_oldest_order_sql(conn, alias: str = "") -> str:
    """Return a portable oldest-first tie-breaker for the discovery queue."""
    prefix = f"{alias}." if alias else ""
    columns = table_columns(conn, "discovery_leads")
    if "first_seen_at" in columns:
        return f"{prefix}first_seen_at ASC NULLS LAST, {prefix}id ASC"
    if "last_discovered_at" in columns:
        return f"{prefix}last_discovered_at ASC NULLS LAST, {prefix}id ASC"
    return f"{prefix}id ASC"
