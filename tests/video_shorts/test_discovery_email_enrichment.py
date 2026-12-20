from __future__ import annotations

from datetime import datetime, timedelta

import duckdb

from app.video_shorts.services import discovery_email_enrichment as enrichment
from app.video_shorts.services.discovery_email_priority import (
    BLOCKED_ENRICHMENT_ERROR,
    TIER_ACTIVE,
    TIER_DOCTOR,
    TIER_EXCLUDED,
    TIER_SPRINT,
    enrichment_tier,
    refresh_enrichment_priorities,
)


def _queue_connection():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_leads (
            id BIGINT PRIMARY KEY,
            youtube_channel_id VARCHAR,
            channel_url VARCHAR,
            status VARCHAR,
            creator_email VARCHAR,
            autopilot_lead_id VARCHAR,
            icp_fit BOOLEAN,
            first_seen_at TIMESTAMP,
            last_discovered_at TIMESTAMP,
            enrichment_attempted_at TIMESTAMP,
            email_enrichment_error VARCHAR,
            email_enrichment_retry_count INTEGER,
            email_source VARCHAR,
            category VARCHAR,
            channel_title VARCHAR,
            creator_name VARCHAR,
            channel_description VARCHAR,
            matched_keyword VARCHAR,
            content_category VARCHAR,
            commercial_or_org BOOLEAN,
            commercial_or_org_reason VARCHAR,
            content_category_classification_error VARCHAR,
            content_category_classified_at TIMESTAMP
        )
        """
    )
    conn.execute("CREATE TABLE autopilot_leads (youtube_channel_id VARCHAR)")
    conn.execute(
        "CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, keyword_group VARCHAR, priority INTEGER)"
    )
    return conn


def test_trakk_caps_default_and_env_config(monkeypatch) -> None:
    monkeypatch.delenv("TRAKK_DAILY_CAP", raising=False)
    monkeypatch.delenv("TRAKK_CYCLE_CAP", raising=False)
    monkeypatch.delenv("DISCOVERY_EMAIL_ENRICH_BATCH_SIZE", raising=False)
    assert enrichment.configured_daily_trakk_cap() == 150
    assert enrichment.configured_auto_batch_size() == 38

    monkeypatch.setenv("TRAKK_DAILY_CAP", "175")
    monkeypatch.setenv("TRAKK_CYCLE_CAP", "44")
    assert enrichment.configured_daily_trakk_cap() == 175
    assert enrichment.configured_auto_batch_size() == 44


def test_claim_queue_is_oldest_first_within_priority_tier() -> None:
    conn = _queue_connection()
    conn.executemany(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, channel_url, status, creator_email,
             autopilot_lead_id, icp_fit, last_discovered_at,
             first_seen_at,
             enrichment_attempted_at, email_enrichment_error,
             email_enrichment_retry_count, email_source, category)
        VALUES (?, ?, ?, 'icp_qualified', '', '', ?, ?, ?, NULL, NULL, 0, '', 'Faith/spirituality')
        """,
        [
            (1, "UC1", "https://youtube.com/channel/UC1", False, datetime(2026, 12, 18, 12), datetime(2026, 12, 18, 12)),
            (2, "UC2", "https://youtube.com/channel/UC2", True, datetime(2026, 12, 17, 12), datetime(2026, 12, 17, 12)),
            (3, "UC3", "https://youtube.com/channel/UC3", True, datetime(2026, 12, 18, 11), datetime(2026, 12, 18, 11)),
        ],
    )

    claimed = enrichment._claim_leads(conn, 3)

    assert [row["id"] for row in claimed] == [2, 3, 1]


def test_failed_trakk_actor_run_retries_once_then_falls_back() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, channel_url, status, creator_email,
             autopilot_lead_id, icp_fit, last_discovered_at,
             enrichment_attempted_at, email_enrichment_error,
             email_enrichment_retry_count, email_source, category)
        VALUES
        (7, 'UC7', 'https://youtube.com/channel/UC7', 'email_failed', '', '', true,
         CURRENT_TIMESTAMP, ?, 'Apify actor status=FAILED', 0, '', 'Cardiology & heart health')
        """,
        [datetime.now() - timedelta(hours=2)],
    )

    claimed = enrichment._claim_leads(conn, 1)

    assert claimed[0]["id"] == 7
    assert claimed[0]["retry_count"] == 1
    assert enrichment._should_fallback_to_hunter("Apify actor status=FAILED", 1) is True
    enrichment._mark_failed(conn, 7, "Apify actor status=FAILED")
    assert enrichment._claim_leads(conn, 1) == []


def test_trakk_detail_source_is_stored_separately() -> None:
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_leads (
            id BIGINT PRIMARY KEY, creator_email VARCHAR, email_confidence INTEGER,
            email_validation VARCHAR, email_validation_scope VARCHAR, email_role VARCHAR,
            is_generic_email BOOLEAN, email_source VARCHAR, email_source_url VARCHAR,
            email_source_type VARCHAR, website VARCHAR, phone VARCHAR, lead_tier VARCHAR,
            has_hidden_email BOOLEAN, protected_email_status VARCHAR,
            email_enriched_at TIMESTAMP, email_enrichment_error VARCHAR, status VARCHAR
        )
        """
    )
    conn.execute("INSERT INTO discovery_leads (id, status) VALUES (9, 'email_enriching')")

    enrichment._mark_enriched(
        conn,
        9,
        {
            "email": "creator@example.com",
            "email_source_type": "website_contact_page",
            "email_source_url": "https://example.com/contact",
        },
    )

    row = conn.execute(
        "SELECT email_source, email_source_type FROM discovery_leads WHERE id=9"
    ).fetchone()
    assert row == ("trakk", "website_contact_page")


def test_doctor_tier_precedes_newer_active_lead() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, channel_url, status, creator_email,
             autopilot_lead_id, icp_fit, last_discovered_at,
             email_enrichment_retry_count, email_source, category)
        VALUES
            (1, 'UC1', '', 'icp_qualified', '', '', true, '2026-12-18 12:00:00', 0, '', 'Faith/spirituality'),
            (2, 'UC2', '', 'icp_qualified', '', '', true, '2026-12-17 12:00:00', 0, '', 'Dental & oral health')
        """
    )

    claimed = enrichment._claim_leads(conn, 2)

    assert [row["id"] for row in claimed] == [2, 1]


def test_current_sprint_precedes_health_then_other() -> None:
    conn = _queue_connection()
    conn.execute(
        "INSERT INTO keyword_queue VALUES (1, 'therapist anxiety', 'mental_health', 20)"
    )
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, status, creator_email, autopilot_lead_id,
             icp_fit, first_seen_at, last_discovered_at, email_enrichment_retry_count,
             email_source, category, matched_keyword)
        VALUES
            (1, 'UC1', 'icp_qualified', '', '', true, '2026-12-01', '2026-12-01', 0, '', 'Faith/spirituality', ''),
            (2, 'UC2', 'icp_qualified', '', '', true, '2026-12-02', '2026-12-02', 0, '', 'Dental & oral health', ''),
            (3, 'UC3', 'icp_qualified', '', '', true, '2026-12-03', '2026-12-03', 0, '', 'Personal development', 'Therapist Anxiety')
        """
    )

    claimed = enrichment._claim_leads(conn, 3)

    assert [row["id"] for row in claimed] == [3, 2, 1]


def test_held_categories_are_not_claimed() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, channel_url, status, creator_email,
             autopilot_lead_id, icp_fit, last_discovered_at,
             email_enrichment_retry_count, email_source, category)
        VALUES
            (1, 'UC1', '', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '', 'Finance/retirement'),
            (2, 'UC2', '', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '', 'Business/marketing/digital products'),
            (3, 'UC3', '', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '', 'Career'),
            (4, 'UC4', '', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '', 'Psychiatry & mental health')
        """
    )

    claimed = enrichment._claim_leads(conn, 10)

    assert [row["id"] for row in claimed] == [4]
    blocked = conn.execute(
        "SELECT email_enrichment_error FROM discovery_leads WHERE id=1"
    ).fetchone()
    assert blocked[0] == BLOCKED_ENRICHMENT_ERROR


def test_commercial_flag_skips_email_enrichment_without_blocking_manual_record() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, status, creator_email, autopilot_lead_id,
             icp_fit, first_seen_at, email_enrichment_retry_count, email_source,
             category, content_category, commercial_or_org, commercial_or_org_reason)
        VALUES (21, 'UC21', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '',
                'Pain management', 'Pain management', true, 'Promotes its own massage devices.')
        """
    )

    assert enrichment._claim_leads(conn, 10) == []
    row = conn.execute(
        "SELECT email_enrichment_excluded, email_enrichment_error, status FROM discovery_leads WHERE id=21"
    ).fetchone()
    assert row == (True, "enrichment skipped: commercial / organization", "icp_qualified")


def test_content_category_controls_priority_when_present() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, status, creator_email, autopilot_lead_id,
             icp_fit, first_seen_at, email_enrichment_retry_count, email_source,
             category, content_category, commercial_or_org)
        VALUES (22, 'UC22', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0, '',
                'Career', 'Psychiatry & mental health', false)
        """
    )

    claimed = enrichment._claim_leads(conn, 10)
    assert [row["id"] for row in claimed] == [22]


def test_unblocked_category_becomes_eligible_again(monkeypatch) -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads
            (id, youtube_channel_id, status, creator_email, autopilot_lead_id,
             icp_fit, last_discovered_at, email_enrichment_retry_count,
             email_source, category, email_enrichment_error)
        VALUES (1, 'UC1', 'icp_qualified', '', '', true, CURRENT_TIMESTAMP, 0,
                '', 'Career', ?)
        """,
        [BLOCKED_ENRICHMENT_ERROR],
    )
    monkeypatch.setattr(
        "app.video_shorts.services.discovery_email_priority.load_blocked_outreach_categories",
        lambda _conn: [],
    )

    refresh_enrichment_priorities(conn)

    row = conn.execute(
        "SELECT email_enrichment_excluded, email_enrichment_error FROM discovery_leads WHERE id=1"
    ).fetchone()
    assert row == (False, None)


def test_clinician_signals_and_health_context() -> None:
    assert enrichment_tier(category="Faith/spirituality", channel_title="Dr. Mina Lee") == TIER_DOCTOR
    assert enrichment_tier(category="Uncategorized", channel_title="Alex Smith, DPT") == TIER_DOCTOR
    assert enrichment_tier(
        category="Uncategorized",
        channel_title="Alex Smith, PhD",
        channel_description="Clinical psychology and patient education",
    ) == TIER_DOCTOR
    assert enrichment_tier(category="Creators: art", channel_title="Alex Smith, PhD") == TIER_ACTIVE
    assert enrichment_tier(category="Personal development", channel_title="How to do better") == TIER_ACTIVE
    assert enrichment_tier(category="Career", channel_title="Dr. Mina Lee") == TIER_EXCLUDED
    assert enrichment_tier(category="Faith/spirituality", keyword_priority=20) == TIER_SPRINT

