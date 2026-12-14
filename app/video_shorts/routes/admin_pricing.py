from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import stripe
from flask import abort, g, render_template, request

from app.video_shorts import video_shorts_bp
from app.video_shorts.pricing_catalog import (
    DEFAULT_AUTOPILOT_OFFER,
    LEGACY_AUTOPILOT_OFFER,
    get_autopilot_plans,
    get_diy_plans,
)
from app.video_shorts.routes.auth import _current_user
from app.video_shorts.services.billing import STRIPE_SECRET_KEY
from app.video_shorts.services.db import get_db_readonly


def _catalog_price_id(plan: dict[str, Any], *, interval: str = "month") -> str:
    env_key = plan.get("stripe_env_key")
    if not env_key:
        env_key = (plan.get("stripe_env_keys") or {}).get(interval)
    return str(os.getenv(str(env_key or "")) or "").strip()


def _autopilot_rows(
    offer: str,
    counts: dict[tuple[str, int], int],
    legacy_users: dict[int, list[dict[str, str]]],
) -> list[dict[str, Any]]:
    return [
        {
            **plan,
            "price_id": _catalog_price_id(plan),
            "user_count": counts.get((offer, int(plan["tier"])), 0),
            "users": legacy_users.get(int(plan["tier"]), []) if offer == LEGACY_AUTOPILOT_OFFER else [],
        }
        for plan in get_autopilot_plans(offer)
    ]


def _diy_rows(counts: dict[str, int]) -> list[dict[str, Any]]:
    return [
        {
            **plan,
            "price_id": _catalog_price_id(plan),
            "user_count": counts.get(str(plan["plan_id"]), 0),
        }
        for plan in get_diy_plans()
    ]


def _stripe_value(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _check_stripe_prices(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    if not STRIPE_SECRET_KEY:
        return {
            row["price_id"] or f"missing:{row.get('name') or row.get('plan_id')}": {
                "error": "Stripe live key is not configured.",
                "has_issue": True,
            }
            for row in rows
            if int(row.get("monthly_price") or 0) > 0
        }
    for row in rows:
        expected_cents = int(row.get("monthly_price") or 0) * 100
        if expected_cents <= 0:
            continue
        price_id = str(row.get("price_id") or "").strip()
        result_key = price_id or f"missing:{row.get('name') or row.get('plan_id')}"
        if not price_id:
            results[result_key] = {"error": "Missing Stripe price ID.", "has_issue": True}
            continue
        if price_id in results:
            continue
        try:
            price = stripe.Price.retrieve(price_id)
            recurring = _stripe_value(price, "recurring", {}) or {}
            unit_amount = _stripe_value(price, "unit_amount")
            interval = _stripe_value(recurring, "interval", "")
            active = bool(_stripe_value(price, "active", False))
            currency = str(_stripe_value(price, "currency", "") or "").upper()
            has_issue = unit_amount != expected_cents or not active
            results[result_key] = {
                "unit_amount": unit_amount,
                "amount": (float(unit_amount) / 100) if unit_amount is not None else None,
                "currency": currency,
                "interval": interval,
                "active": active,
                "expected_cents": expected_cents,
                "has_issue": has_issue,
            }
        except Exception as exc:
            results[result_key] = {"error": str(exc), "has_issue": True}
    return results


@video_shorts_bp.get("/admin/pricing")
def admin_pricing():
    current_user = getattr(g, "vs_current_user", None) or _current_user()
    if not current_user or str(current_user.get("role") or "").strip().lower() != "admin":
        abort(403)

    conn = get_db_readonly()
    try:
        autopilot_counts = {
            (str(row[0] or "").strip(), int(row[1] or 15)): int(row[2] or 0)
            for row in conn.execute(
                """
                SELECT pricing_offer, COALESCE(service_tier, 15), COUNT(*)
                FROM shorts_users
                WHERE lower(COALESCE(service_mode, '')) = 'autopilot'
                  AND pricing_offer IN (?, ?)
                GROUP BY pricing_offer, COALESCE(service_tier, 15)
                """,
                [DEFAULT_AUTOPILOT_OFFER, LEGACY_AUTOPILOT_OFFER],
            ).fetchall()
        }
        legacy_users: dict[int, list[dict[str, str]]] = {}
        for tier, name, email in conn.execute(
            """
            SELECT COALESCE(service_tier, 15),
                   COALESCE(NULLIF(name, ''), NULLIF(username, ''), '—'),
                   COALESCE(NULLIF(email, ''), NULLIF(username, ''), '—')
            FROM shorts_users
            WHERE lower(COALESCE(service_mode, '')) = 'autopilot'
              AND pricing_offer = ?
            ORDER BY COALESCE(service_tier, 15), lower(COALESCE(email, username, ''))
            """,
            [LEGACY_AUTOPILOT_OFFER],
        ).fetchall():
            legacy_users.setdefault(int(tier or 15), []).append({"name": str(name), "email": str(email)})

        diy_counts = {
            str(row[0] or "plan_free"): int(row[1] or 0)
            for row in conn.execute(
                """
                SELECT COALESCE(NULLIF(plan_id, ''), 'plan_free'), COUNT(*)
                FROM shorts_users
                WHERE lower(COALESCE(service_mode, 'self')) <> 'autopilot'
                GROUP BY COALESCE(NULLIF(plan_id, ''), 'plan_free')
                """
            ).fetchall()
        }
        null_offer_count = int(
            conn.execute(
                """
                SELECT COUNT(*)
                FROM shorts_users
                WHERE lower(COALESCE(service_mode, '')) = 'autopilot'
                  AND pricing_offer IS NULL
                """
            ).fetchone()[0]
            or 0
        )
    finally:
        conn.close()

    current_rows = _autopilot_rows(DEFAULT_AUTOPILOT_OFFER, autopilot_counts, legacy_users)
    legacy_rows = _autopilot_rows(LEGACY_AUTOPILOT_OFFER, autopilot_counts, legacy_users)
    diy_rows = _diy_rows(diy_counts)
    all_rows = current_rows + legacy_rows + diy_rows
    stripe_requested = request.args.get("check_stripe") == "1"
    stripe_results = _check_stripe_prices(all_rows) if stripe_requested else {}

    return render_template(
        "shorts_admin_pricing.html",
        admin_title="Pricing",
        current_offer=DEFAULT_AUTOPILOT_OFFER,
        legacy_offer=LEGACY_AUTOPILOT_OFFER,
        current_rows=current_rows,
        legacy_rows=legacy_rows,
        diy_rows=diy_rows,
        null_offer_count=null_offer_count,
        stripe_requested=stripe_requested,
        stripe_results=stripe_results,
        stripe_checked_at=datetime.now(timezone.utc) if stripe_requested else None,
    )
