from app.video_shorts.pricing_catalog import (
    DEFAULT_AUTOPILOT_OFFER,
    LEGACY_AUTOPILOT_OFFER,
    get_autopilot_offer,
    get_autopilot_plans,
    get_diy_plans,
)


def test_autopilot_catalog_defaults_null_and_unknown_to_current_offer(caplog):
    assert get_autopilot_offer({"pricing_offer": None}) == DEFAULT_AUTOPILOT_OFFER
    assert "NULL/empty" in caplog.text
    assert get_autopilot_offer({"pricing_offer": "unexpected"}) == DEFAULT_AUTOPILOT_OFFER


def test_autopilot_catalog_keeps_explicit_legacy_only():
    assert get_autopilot_offer({"pricing_offer": LEGACY_AUTOPILOT_OFFER}) == LEGACY_AUTOPILOT_OFFER
    assert [plan["monthly_price"] for plan in get_autopilot_plans(DEFAULT_AUTOPILOT_OFFER)] == [49, 89, 129, 169]
    assert [plan["monthly_price"] for plan in get_autopilot_plans(LEGACY_AUTOPILOT_OFFER)] == [20, 40, 60, 80]


def test_diy_catalog_exposes_only_monthly_public_plans():
    plans = get_diy_plans()
    assert [(plan["name"], plan["monthly_price"], plan["exports"], plan["source_hours"]) for plan in plans] == [
        ("Free", 0, 10, 1),
        ("Starter", 9, 30, 3),
        ("Creator", 19, 90, 9),
    ]
    assert all(plan["plan_id"] != "plan_100gb" for plan in plans)
