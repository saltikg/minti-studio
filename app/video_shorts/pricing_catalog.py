from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any, Mapping


logger = logging.getLogger(__name__)

DEFAULT_AUTOPILOT_OFFER = "autopilot_lp_v1"
LEGACY_AUTOPILOT_OFFER = "legacy_v0"

_AUTOPILOT_OFFERS = {
    DEFAULT_AUTOPILOT_OFFER: (
        {"tier": 15, "name": "Autopilot 15", "shorts": 15, "monthly_price": 49, "stripe_env_key": "AUTOPILOT_LP_V1_PRICE_15"},
        {"tier": 30, "name": "Autopilot 30", "shorts": 30, "monthly_price": 89, "stripe_env_key": "AUTOPILOT_LP_V1_PRICE_30"},
        {"tier": 45, "name": "Autopilot 45", "shorts": 45, "monthly_price": 129, "stripe_env_key": "AUTOPILOT_LP_V1_PRICE_45"},
        {"tier": 60, "name": "Autopilot 60", "shorts": 60, "monthly_price": 169, "stripe_env_key": "AUTOPILOT_LP_V1_PRICE_60"},
    ),
    LEGACY_AUTOPILOT_OFFER: (
        {"tier": 15, "name": "Autopilot 15", "shorts": 15, "monthly_price": 20, "stripe_env_key": "STRIPE_PRICE_AUTOPILOT_15_MONTH"},
        {"tier": 30, "name": "Autopilot 30", "shorts": 30, "monthly_price": 40, "stripe_env_key": "STRIPE_PRICE_AUTOPILOT_30_MONTH"},
        {"tier": 45, "name": "Autopilot 45", "shorts": 45, "monthly_price": 60, "stripe_env_key": "STRIPE_PRICE_AUTOPILOT_45_MONTH"},
        {"tier": 60, "name": "Autopilot 60", "shorts": 60, "monthly_price": 80, "stripe_env_key": "STRIPE_PRICE_AUTOPILOT_60_MONTH"},
    ),
}

# Studio and yearly metadata remain here only so existing Stripe subscriptions
# and historical database rows can still be recognized. They are not returned
# by get_diy_plans() and cannot be purchased through checkout.
_DIY_PLANS = (
    {
        "plan_id": "plan_free", "name": "Free", "exports": 10, "source_hours": 1,
        "monthly_price": 0, "storage_bytes": 2 * 1024 ** 3, "transcription_minutes": 60,
        "render_priority": 0, "max_concurrent_jobs": 1, "sort_order": 0,
        "stripe_env_keys": {}, "historical_yearly_price": 0, "purchase_enabled": True,
    },
    {
        "plan_id": "plan_2gb", "name": "Starter", "exports": 30, "source_hours": 3,
        "monthly_price": 9, "storage_bytes": 2 * 1024 ** 3, "transcription_minutes": 180,
        "render_priority": 10, "max_concurrent_jobs": 2, "sort_order": 1,
        "stripe_env_keys": {"month": "STRIPE_PRICE_PLAN_2GB_MONTH", "year": "STRIPE_PRICE_PLAN_2GB_YEAR"},
        "historical_yearly_price": 90, "purchase_enabled": True,
    },
    {
        "plan_id": "plan_10gb", "name": "Creator", "exports": 90, "source_hours": 9,
        "monthly_price": 19, "storage_bytes": 10 * 1024 ** 3, "transcription_minutes": 540,
        "render_priority": 20, "max_concurrent_jobs": 2, "sort_order": 2,
        "stripe_env_keys": {"month": "STRIPE_PRICE_PLAN_10GB_MONTH", "year": "STRIPE_PRICE_PLAN_10GB_YEAR"},
        "historical_yearly_price": 180, "purchase_enabled": True,
    },
    {
        "plan_id": "plan_100gb", "name": "Studio", "exports": 270, "source_hours": 27,
        "monthly_price": 49, "storage_bytes": 100 * 1024 ** 3, "transcription_minutes": 1620,
        "render_priority": 30, "max_concurrent_jobs": 3, "sort_order": 3,
        "stripe_env_keys": {"month": "STRIPE_PRICE_PLAN_100GB_MONTH", "year": "STRIPE_PRICE_PLAN_100GB_YEAR"},
        "historical_yearly_price": 450, "purchase_enabled": False,
    },
)


def get_autopilot_offer(user: Any) -> str:
    if isinstance(user, Mapping):
        raw_offer = user.get("pricing_offer")
    else:
        raw_offer = user
    offer = str(raw_offer or "").strip().lower()
    if offer == LEGACY_AUTOPILOT_OFFER:
        return LEGACY_AUTOPILOT_OFFER
    if offer == DEFAULT_AUTOPILOT_OFFER:
        return DEFAULT_AUTOPILOT_OFFER
    if not offer:
        logger.warning("Autopilot user has NULL/empty pricing_offer; defaulting to %s", DEFAULT_AUTOPILOT_OFFER)
    else:
        logger.warning("Unknown Autopilot pricing_offer=%r; defaulting to %s", offer, DEFAULT_AUTOPILOT_OFFER)
    return DEFAULT_AUTOPILOT_OFFER


def get_autopilot_plans(offer: Any = DEFAULT_AUTOPILOT_OFFER) -> list[dict[str, Any]]:
    resolved_offer = get_autopilot_offer(offer)
    return [deepcopy(plan) for plan in _AUTOPILOT_OFFERS[resolved_offer]]


def get_autopilot_plan(offer: Any, tier: Any) -> dict[str, Any] | None:
    try:
        normalized_tier = int(tier)
    except (TypeError, ValueError):
        return None
    return next((plan for plan in get_autopilot_plans(offer) if plan["tier"] == normalized_tier), None)


def get_diy_plans() -> list[dict[str, Any]]:
    return [deepcopy(plan) for plan in _DIY_PLANS if plan["purchase_enabled"]]


def get_storage_plan_definitions() -> list[dict[str, Any]]:
    return [deepcopy(plan) for plan in _DIY_PLANS]


def get_diy_plan(plan_id: Any, *, include_historical: bool = False) -> dict[str, Any] | None:
    normalized = str(plan_id or "").strip()
    plans = get_storage_plan_definitions() if include_historical else get_diy_plans()
    return next((plan for plan in plans if plan["plan_id"] == normalized), None)
