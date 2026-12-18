from __future__ import annotations

from datetime import datetime, timedelta

import duckdb

from app.video_shorts.services import discovery_email_enrichment as enrichment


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
            last_discovered_at TIMESTAMP,
            enrichment_attempted_at TIMESTAMP,
            email_enrichment_error VARCHAR,
            email_enrichment_retry_count INTEGER,
            email_source VARCHAR
        )
        """
    )
    conn.execute("CREATE TABLE autopilot_leads (youtube_channel_id VARCHAR)")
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


def test_claim_queue_prioritizes_icp_then_newest() -> None:
    conn = _queue_connection()
    conn.executemany(
        "INSERT INTO discovery_leads VALUES (?, ?, ?, 'icp_qualified', '', '', ?, ?, NULL, NULL, 0, '')",
        [
            (1, "UC1", "https://youtube.com/channel/UC1", False, datetime(2026, 12, 18, 12)),
            (2, "UC2", "https://youtube.com/channel/UC2", True, datetime(2026, 12, 17, 12)),
            (3, "UC3", "https://youtube.com/channel/UC3", True, datetime(2026, 12, 18, 11)),
        ],
    )

    claimed = enrichment._claim_leads(conn, 3)

    assert [row["id"] for row in claimed] == [3, 2, 1]


def test_failed_trakk_actor_run_retries_once_then_falls_back() -> None:
    conn = _queue_connection()
    conn.execute(
        """
        INSERT INTO discovery_leads VALUES
        (7, 'UC7', 'https://youtube.com/channel/UC7', 'email_failed', '', '', true,
         CURRENT_TIMESTAMP, ?, 'Apify actor status=FAILED', 0, '')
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

