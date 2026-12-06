import os

import psycopg
import pytest

from app.video_shorts.routes import generation
from app.video_shorts.services.db import PostgresCompatConnection


def test_share_yes_intent_metrics_executes_against_postgres():
    database_url = os.getenv("TEST_POSTGRES_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is required for the PostgreSQL integration test")

    raw_conn = psycopg.connect(database_url)
    conn = PostgresCompatConnection(raw_conn)
    try:
        conn.execute(
            """
            CREATE TEMP TABLE user_events (
                event_name VARCHAR NOT NULL,
                metadata JSONB NOT NULL
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            INSERT INTO user_events (event_name, metadata)
            VALUES
              ('share_watch_progress', CAST(? AS JSONB)),
              ('lead_feed_card_seen', CAST(? AS JSONB)),
              ('lead_feed_card_seen', CAST(? AS JSONB)),
              ('lead_feed_item_active', CAST(? AS JSONB)),
              ('share_watch_progress', CAST(? AS JSONB))
            """,
            [
                '{"share_link_id":"423","percent_watched":62.04}',
                '{"share_link_id":"423","card_type":"card_a","item_position":2}',
                '{"share_link_id":"423","card_type":"end_card","item_position":3}',
                '{"share_link_id":"423","item_position":3}',
                '{"share_link_id":"other","percent_watched":99}',
            ],
        )

        assert generation._share_yes_intent_metrics(conn, "423") == (62.04, 2, 3)
    finally:
        raw_conn.rollback()
        conn.close()
