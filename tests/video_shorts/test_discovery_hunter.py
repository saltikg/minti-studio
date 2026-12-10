from __future__ import annotations

import duckdb

from app.video_shorts.services import discovery_hunter


def test_platform_domains_are_skipped() -> None:
    assert discovery_hunter.normalize_real_website("https://linktr.ee/a-doctor") == ""
    assert discovery_hunter.normalize_real_website("https://www.instagram.com/a-doctor") == ""
    assert discovery_hunter.normalize_real_website("https://maikasteinborn.com/contact") == "https://maikasteinborn.com/contact"


def test_email_selection_prefers_personal_and_rejects_service_addresses() -> None:
    selected = discovery_hunter.select_hunter_email(
        [
            {"value": "support@creator.example", "type": "generic", "confidence": 100},
            {"value": "info@creator.example", "type": "generic", "confidence": 99},
            {
                "value": "maika@creator.example",
                "type": "personal",
                "first_name": "Maika",
                "last_name": "Steinborn",
                "confidence": 83,
                "verification": {"status": "valid"},
            },
            {"value": "noreply@creator.example", "type": "personal", "confidence": 100},
        ],
        creator_name="Dr. Maika Steinborn",
        channel_title="Dr. Maika Steinborn",
    )

    assert selected is not None
    assert selected["email"] == "maika@creator.example"
    assert selected["accepted"] is True


def test_email_selection_keeps_unverified_personal_for_manual_review() -> None:
    selected = discovery_hunter.select_hunter_email(
        [
            {"value": "hello@creator.example", "type": "generic", "confidence": 95},
            {
                "value": "kate@creator.example",
                "type": "personal",
                "first_name": "Kate",
                "confidence": 65,
                "verification": {"status": "unknown"},
            },
        ],
        creator_name="Kate Northrup",
    )

    assert selected is not None
    assert selected["email"] == "kate@creator.example"
    assert selected["accepted"] is False


def test_monthly_credit_guard_counts_each_reserved_call(monkeypatch) -> None:
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE discovery_leads (id BIGINT PRIMARY KEY)")
    monkeypatch.setattr(discovery_hunter, "HUNTER_MONTHLY_CREDIT_LIMIT", 2)

    first = discovery_hunter._reserve_hunter_credit(conn, lead_id=1, domain="one.example")
    second = discovery_hunter._reserve_hunter_credit(conn, lead_id=2, domain="two.example")
    assert first
    assert second
    discovery_hunter._finish_hunter_usage(
        conn, first, status="not_found", credits_used=0
    )
    discovery_hunter._finish_hunter_usage(
        conn, second, status="found_verified", credits_used=1
    )

    assert discovery_hunter._reserve_hunter_credit(
        conn, lead_id=3, domain="three.example"
    ) is None
    usage = discovery_hunter.hunter_usage_status(conn)
    assert usage["calls"] == 2
    assert usage["credits_used"] == 1
    assert usage["credits_guarded"] == 2
    assert usage["limit_reached"] is True
