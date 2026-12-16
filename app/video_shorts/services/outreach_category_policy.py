from __future__ import annotations

import json
from typing import Iterable

from app.video_shorts.services.db import ensure_prompt_settings_schema


SETTING_KEY = "outreach_blocked_categories"
DEFAULT_BLOCKED_CATEGORIES = (
    "Finance/retirement",
    "Business/marketing/digital products",
    "Career",
)


def normalize_category(value: object) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def clean_categories(values: Iterable[object]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        label = " ".join(str(value or "").strip().split())[:160]
        key = normalize_category(label)
        if label and key not in seen:
            seen.add(key)
            result.append(label)
    return result


def load_blocked_outreach_categories(conn) -> list[str]:
    try:
        row = conn.execute(
            "SELECT value FROM shorts_prompt_settings WHERE key = ? LIMIT 1",
            [SETTING_KEY],
        ).fetchone()
    except Exception:
        row = None
    if not row or not row[0]:
        return list(DEFAULT_BLOCKED_CATEGORIES)
    try:
        payload = json.loads(str(row[0]))
    except (TypeError, ValueError, json.JSONDecodeError):
        payload = []
    return clean_categories(payload if isinstance(payload, list) else [])


def save_blocked_outreach_categories(conn, values: Iterable[object], *, updated_by: str = "") -> list[str]:
    categories = clean_categories(values)
    ensure_prompt_settings_schema(conn)
    conn.execute(
        """
        INSERT INTO shorts_prompt_settings (key, value, updated_at, updated_by)
        VALUES (?, ?, CURRENT_TIMESTAMP, ?)
        ON CONFLICT (key) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP,
            updated_by = excluded.updated_by
        """,
        [SETTING_KEY, json.dumps(categories, ensure_ascii=False), str(updated_by or "")[:200]],
    )
    return categories


def category_is_blocked(category: object, blocked_categories: Iterable[object]) -> bool:
    return normalize_category(category) in {
        normalize_category(value) for value in blocked_categories if normalize_category(value)
    }
