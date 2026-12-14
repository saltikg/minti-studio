from __future__ import annotations

import json
from typing import Any, Iterable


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


def classify_discovery_channel_categories(
    client,
    *,
    model: str,
    channels: Iterable[dict[str, Any]],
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
    allowed = list(CANONICAL_DISCOVERY_CATEGORIES) + ["Uncategorized"]
    prompt = (
        "Classify each YouTube channel by what its channel content is primarily about. "
        "Use only the supplied channel name, description, and recent video titles. "
        "Do not infer from a discovery/search keyword; none is supplied. Choose exactly one allowed category. "
        "Use Uncategorized when the evidence is weak, the channel spans unrelated topics, or none fits. "
        "Return strict JSON only as {\"assignments\":[{\"id\":\"...\",\"category\":\"...\",\"reason\":\"one short sentence\"}]}\n\n"
        f"Allowed categories: {json.dumps(allowed)}\n"
        f"Definitions: {json.dumps(CANONICAL_DISCOVERY_CATEGORY_DESCRIPTIONS, ensure_ascii=False)}\n\n"
        f"Channels: {json.dumps(inputs, ensure_ascii=False)}"
    )
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": "You classify clinician YouTube channels into a fixed medical taxonomy using channel content only. Return JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0,
    )
    payload = json.loads((response.choices[0].message.content or "").strip())
    expected_ids = {item["id"] for item in inputs if item["id"]}
    allowed_set = set(allowed)
    results: dict[str, dict[str, str]] = {}
    for item in payload.get("assignments") or []:
        lead_id = str(item.get("id") or "").strip()
        category = str(item.get("category") or "").strip()
        if lead_id not in expected_ids or category not in allowed_set:
            continue
        results[lead_id] = {
            "category": category,
            "reason": " ".join(str(item.get("reason") or "").split())[:500],
        }
    return results
