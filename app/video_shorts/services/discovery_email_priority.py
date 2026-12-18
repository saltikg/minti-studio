from __future__ import annotations

import re
from typing import Any, Iterable

from app.video_shorts.services.db import table_columns
from app.video_shorts.services.outreach_category_policy import (
    DEFAULT_BLOCKED_CATEGORIES,
    category_is_blocked,
    load_blocked_outreach_categories,
)


TIER_DOCTOR = 1
TIER_ACTIVE = 2
TIER_EXCLUDED = 99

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
    blocked_categories: Iterable[Any] = DEFAULT_BLOCKED_CATEGORIES,
) -> int:
    if category_is_blocked(category, blocked_categories):
        return TIER_EXCLUDED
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
    blocked = load_blocked_outreach_categories(conn)
    rows = conn.execute(
        """
        SELECT id, category, channel_title, creator_name, channel_description
        FROM discovery_leads
        WHERE COALESCE(creator_email, '') = ''
          AND status IN ('icp_qualified', 'email_failed', 'email_enriching')
        """
    ).fetchall()
    updates = []
    counts = {"tier_1": 0, "tier_2": 0, "excluded": 0}
    for row in rows:
        tier = enrichment_tier(
            category=row[1],
            channel_title=row[2],
            creator_name=row[3],
            channel_description=row[4],
            blocked_categories=blocked,
        )
        label = "excluded" if tier == TIER_EXCLUDED else f"tier_{tier}"
        counts[label] += 1
        updates.append([tier, tier == TIER_EXCLUDED, row[0]])
    if updates:
        conn.executemany(
            """
            UPDATE discovery_leads
            SET email_enrichment_priority=?, email_enrichment_excluded=?
            WHERE id=?
            """,
            updates,
        )
    return counts
