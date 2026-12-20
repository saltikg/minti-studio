from __future__ import annotations

import json
from typing import Any, Iterable

from app.video_shorts.services.db import table_columns


CONTENT_CATEGORY_MODEL = "gpt-4.1-mini"
CONTENT_CATEGORY_INPUT_USD_PER_MILLION = 0.40
CONTENT_CATEGORY_OUTPUT_USD_PER_MILLION = 1.60

CATEGORY_ALIASES = {
    "mental_health": "Psychiatry & mental health",
    "functional_integrative_medicine": "Functional/integrative medicine",
    "gastro": "Gastroenterology & gut health",
    "cardiology": "Cardiology & heart health",
    "urology": "Urology & men's health",
    "dental": "Dental & oral health",
    "physical_therapy": "Physical therapy & back/neck pain",
    "metabolic_endocrine": "Endocrinology, diabetes & thyroid",
}


CANONICAL_DISCOVERY_CATEGORIES = (
    "functional_integrative_medicine",
    "dental",
    "physical_therapy",
    "mental_health",
    "cardiology",
    "metabolic_endocrine",
    "gastro",
    "urology",
    "dermatology",
)


CANONICAL_DISCOVERY_CATEGORY_DESCRIPTIONS = {
    "functional_integrative_medicine": "Functional, integrative, holistic, or root-cause medicine across multiple body systems.",
    "dental": "Dentistry, orthodontics, oral surgery, or oral health.",
    "physical_therapy": "Physical therapy, rehabilitation, mobility, pelvic floor therapy, or musculoskeletal recovery.",
    "mental_health": "Psychiatry, psychology, psychotherapy, counseling, or clinical mental health.",
    "cardiology": "Cardiology, heart disease, blood pressure, cholesterol, or cardiovascular care.",
    "metabolic_endocrine": "Endocrinology, diabetes, thyroid, obesity medicine, hormones, or metabolic health.",
    "gastro": "Gastroenterology, digestive health, liver health, or clinical gut-health care.",
    "urology": "Urology, urinary health, prostate health, or clinical men's sexual health.",
    "dermatology": "Dermatology, skin disease, hair loss, or clinical skin care.",
}


def ensure_canonical_discovery_categories(conn) -> int:
    """Add the durable content categories without changing existing taxonomy rows."""
    inserted = 0
    for category in CANONICAL_DISCOVERY_CATEGORIES:
        row = conn.execute(
            """
            INSERT INTO discovery_categories (name, status, source, created_at)
            VALUES (?, 'active', 'canonical_taxonomy', CURRENT_TIMESTAMP)
            ON CONFLICT (name) DO NOTHING
            RETURNING id
            """,
            [category],
        ).fetchone()
        inserted += int(bool(row))
    return inserted


def _clean_titles(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [" ".join(str(value or "").split())[:240] for value in values[:15] if str(value or "").strip()]


def canonical_category_name(value: Any) -> str:
    clean = " ".join(str(value or "").split())
    alias = CATEGORY_ALIASES.get(clean.casefold())
    return alias or clean


def normalize_active_categories(values: Iterable[Any]) -> list[str]:
    categories: list[str] = []
    seen: set[str] = set()
    for value in values:
        category = canonical_category_name(value)
        key = category.casefold()
        if not category or key == "uncategorized" or key in seen:
            continue
        seen.add(key)
        categories.append(category)
    return categories


def load_active_content_categories(conn) -> list[str]:
    if not table_columns(conn, "discovery_categories"):
        return normalize_active_categories(CANONICAL_DISCOVERY_CATEGORIES)
    rows = conn.execute(
        """
        SELECT name
        FROM discovery_categories
        WHERE lower(COALESCE(status, 'active')) NOT IN ('excluded', 'dropped')
        ORDER BY lower(name), id
        """
    ).fetchall()
    return normalize_active_categories(row[0] for row in rows)


def ensure_content_category_schema(conn) -> None:
    columns = table_columns(conn, "discovery_leads")
    additions = {
        "content_category": "TEXT",
        "commercial_or_org": "BOOLEAN",
        "commercial_or_org_reason": "TEXT",
        "content_category_classification_error": "TEXT",
        "content_category_classified_at": "TIMESTAMP",
    }
    for column, column_type in additions.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE discovery_leads ADD COLUMN {column} {column_type}")


def estimated_content_category_cost(*, prompt_tokens: int, completion_tokens: int) -> float:
    return (
        max(0, int(prompt_tokens or 0)) * CONTENT_CATEGORY_INPUT_USD_PER_MILLION
        + max(0, int(completion_tokens or 0)) * CONTENT_CATEGORY_OUTPUT_USD_PER_MILLION
    ) / 1_000_000


def effective_category_sql(alias: str = "", *, include_raw_json: bool = True) -> str:
    prefix = f"{alias}." if alias else ""
    values = [
        f"NULLIF(trim(COALESCE({prefix}content_category, '')), '')",
        f"NULLIF(trim(COALESCE({prefix}category, '')), '')",
    ]
    if include_raw_json:
        values.extend((f"{prefix}raw_json->>'category'", f"{prefix}raw_json->>'niche'"))
    values.append("'Uncategorized'")
    return f"COALESCE({', '.join(values)})"


def classify_discovery_channel_categories(
    client,
    *,
    model: str,
    channels: Iterable[dict[str, Any]],
    categories: Iterable[str] | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, dict[str, str]]:
    """Classify channels from channel content only; search keywords are deliberately absent."""
    inputs = []
    for channel in channels:
        inputs.append(
            {
                "id": str(channel.get("id") or ""),
                "channel_name": " ".join(str(channel.get("channel_title") or "").split())[:200],
                "description": " ".join(str(channel.get("channel_description") or "").split())[:1800],
                "recent_video_titles": _clean_titles(channel.get("recent_video_titles")),
            }
        )
    if not inputs:
        return {}
    allowed_categories = normalize_active_categories(categories or CANONICAL_DISCOVERY_CATEGORIES)
    allowed = allowed_categories + ["Uncategorized"]
    prompt = (
        "Classify each YouTube channel by what its channel content is primarily about. "
        "Use only the supplied channel name, description, and recent video titles. "
        "Do not infer from a discovery/search keyword; none is supplied. Choose exactly one allowed category. "
        "Use Uncategorized when the evidence is weak, the channel spans unrelated topics, or none fits. "
        "Also decide commercial_or_org. Set it true when the channel mainly promotes its own products or devices, "
        "is a clinic or treatment center, a multi-doctor practice or team, an official organization or university, "
        "or a media brand. An individual creator who has a practice but mainly teaches is false. "
        "This flag describes who operates the channel, not whether the creator makes money. A named individual is false "
        "when they mainly teach, even if they mention their own practice, appointments, consultations, book, course, "
        "membership, coaching, university employment, or other paid services. Do not treat the words official, practice, "
        "founder, or clinic in a solo creator's bio as sufficient. Mark true only when the channel's primary identity is "
        "the product/device brand, clinic or treatment center, multi-person practice/team, institution, or media company. "
        "First choose commercial_basis: individual_educator, product_brand, clinic_team, organization, or media_brand. "
        "A doctor, therapist, lawyer, coach, or other named professional offering their own services is individual_educator, "
        "including when they work at or own a solo practice. clinic_team requires the channel itself to represent a clinic, "
        "treatment center, or multi-person practice rather than a named person's educational channel. "
        "Return strict JSON only as {\"assignments\":[{\"id\":\"...\",\"category\":\"...\","
        "\"reason\":\"one short sentence\",\"commercial_or_org\":true|false,"
        "\"commercial_basis\":\"individual_educator|product_brand|clinic_team|organization|media_brand\","
        "\"commercial_reason\":\"one short sentence or empty\"}]}\n\n"
        f"Allowed categories: {json.dumps(allowed)}\n"
        f"Channels: {json.dumps(inputs, ensure_ascii=False)}"
    )
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": "You classify YouTube channels into a supplied taxonomy using channel content only and identify commercial or organizational channels. Return JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0,
        max_tokens=max(600, min(8000, len(inputs) * 160)),
    )
    response_usage = getattr(response, "usage", None)
    if usage is not None and response_usage is not None:
        usage["prompt_tokens"] = int(usage.get("prompt_tokens", 0)) + int(getattr(response_usage, "prompt_tokens", 0) or 0)
        usage["completion_tokens"] = int(usage.get("completion_tokens", 0)) + int(getattr(response_usage, "completion_tokens", 0) or 0)
    payload = json.loads((response.choices[0].message.content or "").strip())
    expected_ids = {item["id"] for item in inputs if item["id"]}
    allowed_set = set(allowed)
    results: dict[str, dict[str, str]] = {}
    for item in payload.get("assignments") or []:
        lead_id = str(item.get("id") or "").strip()
        category = canonical_category_name(item.get("category"))
        if lead_id not in expected_ids or category not in allowed_set:
            continue
        commercial_or_org = item.get("commercial_or_org")
        if not isinstance(commercial_or_org, bool):
            continue
        commercial_basis = str(item.get("commercial_basis") or "").strip()
        if commercial_basis in {"individual_educator", "product_brand", "clinic_team", "organization", "media_brand"}:
            commercial_or_org = commercial_basis != "individual_educator"
        commercial_reason = " ".join(str(item.get("commercial_reason") or "").split())[:500]
        if commercial_or_org and not commercial_reason:
            continue
        results[lead_id] = {
            "category": category,
            "reason": " ".join(str(item.get("reason") or "").split())[:500],
            "commercial_or_org": commercial_or_org,
            "commercial_reason": commercial_reason,
        }
    return results
