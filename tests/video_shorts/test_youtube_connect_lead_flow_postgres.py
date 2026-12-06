import os
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from flask import Flask

from app.video_shorts.routes import auth
from app.video_shorts.services.db import PostgresCompatConnection
from app.video_shorts.services.onboarding_magic_links import (
    YOUTUBE_CONNECT_TOKEN_LANDING,
    YOUTUBE_CONNECT_TOKEN_PURPOSE,
    hash_onboarding_magic_token,
    mint_youtube_connect_token,
)


def test_pending_yes_activation_query_runs_against_postgres():
    database_url = os.getenv("TEST_POSTGRES_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is required for the PostgreSQL integration test")

    raw_conn = psycopg.connect(database_url, options="-c search_path=pg_temp,main,public")
    conn = PostgresCompatConnection(raw_conn)
    try:
        conn.execute(
            """
            CREATE TEMP TABLE shorts_users (
                id VARCHAR PRIMARY KEY,
                pending_service_intent VARCHAR,
                service_mode VARCHAR
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            CREATE TEMP TABLE autopilot_leads (
                id VARCHAR PRIMARY KEY,
                user_id VARCHAR,
                brand_id VARCHAR,
                converted_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            CREATE TEMP TABLE short_share_links (
                id BIGINT PRIMARY KEY,
                autopilot_lead_id VARCHAR
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            CREATE TEMP TABLE user_events (
                event_name VARCHAR,
                metadata JSONB
            ) ON COMMIT DROP
            """
        )
        conn.execute("INSERT INTO shorts_users VALUES ('user-1','autopilot',NULL)")
        conn.execute("INSERT INTO autopilot_leads VALUES ('lead-1','user-1','brand-1',NULL,now())")
        conn.execute("INSERT INTO short_share_links VALUES (423,'lead-1')")
        conn.execute(
            "INSERT INTO user_events VALUES ('share_yes_intent', CAST(? AS JSONB))",
            ['{"share_link_id":"423","is_internal":false,"is_bot":false}'],
        )

        assert auth._pending_yes_lead_for_youtube_activation(
            conn, user_id="user-1", brand_id="brand-1"
        )[:2] == ("lead-1", "brand-1")
        conn.execute(
            "UPDATE user_events SET metadata = CAST(? AS JSONB)",
            ['{"share_link_id":"423","is_internal":true,"is_bot":false}'],
        )
        assert auth._pending_yes_lead_for_youtube_activation(
            conn, user_id="user-1", brand_id="brand-1"
        ) is None
    finally:
        raw_conn.rollback()
        conn.close()


def test_youtube_connect_token_contract_runs_against_postgres():
    database_url = os.getenv("TEST_POSTGRES_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is required for the PostgreSQL integration test")

    raw_conn = psycopg.connect(database_url, options="-c search_path=pg_temp,main,public")
    conn = PostgresCompatConnection(raw_conn)
    try:
        conn.execute(
            """
            CREATE TEMP TABLE shorts_users (
                id VARCHAR PRIMARY KEY,
                email VARCHAR,
                username VARCHAR,
                name VARCHAR
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            CREATE TEMP TABLE autopilot_leads (
                id VARCHAR PRIMARY KEY,
                user_id VARCHAR,
                recipient_name VARCHAR,
                creator_name VARCHAR
            ) ON COMMIT DROP
            """
        )
        conn.execute(
            """
            CREATE TEMP TABLE onboarding_magic_links (
                id BIGSERIAL PRIMARY KEY,
                token_hash VARCHAR NOT NULL,
                recipient_email VARCHAR NOT NULL,
                recipient_name VARCHAR,
                share_link_id BIGINT,
                share_link_token VARCHAR,
                user_id VARCHAR,
                autopilot_lead_id VARCHAR,
                purpose VARCHAR,
                landing VARCHAR,
                language VARCHAR,
                trial_days INTEGER,
                expires_at TIMESTAMP NOT NULL,
                used_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                clicked_at TIMESTAMP,
                clicked_user_agent TEXT,
                clicked_ip_hash VARCHAR,
                engaged_at TIMESTAMP
            ) ON COMMIT DROP
            """
        )
        conn.execute("INSERT INTO shorts_users VALUES ('user-1','lead@example.com','lead@example.com','Lead')")
        conn.execute("INSERT INTO autopilot_leads VALUES ('lead-1','user-1','Lead',NULL)")

        app = Flask(__name__)
        app.config["BASE_URL"] = "https://mintistudio.com"
        with app.test_request_context("/", base_url="https://mintistudio.com"):
            minted = mint_youtube_connect_token(
                autopilot_lead_id="lead-1",
                user_id="user-1",
                conn=conn,
            )
        row = conn.execute(
            """
            SELECT token_hash, purpose, landing, expires_at, used_at
            FROM onboarding_magic_links
            WHERE autopilot_lead_id = 'lead-1'
            """
        ).fetchone()
        assert row[0] == hash_onboarding_magic_token(minted["token"])
        assert minted["token"] not in row[0]
        assert row[1:3] == (YOUTUBE_CONNECT_TOKEN_PURPOSE, YOUTUBE_CONNECT_TOKEN_LANDING)
        assert datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=71) < row[3]

        first_use = conn.execute(
            """
            UPDATE onboarding_magic_links
            SET used_at = now()
            WHERE token_hash = ?
              AND used_at IS NULL
              AND purpose = ?
              AND landing = ?
              AND expires_at >= now()
            RETURNING id
            """,
            [row[0], YOUTUBE_CONNECT_TOKEN_PURPOSE, YOUTUBE_CONNECT_TOKEN_LANDING],
        ).fetchone()
        second_use = conn.execute(
            """
            UPDATE onboarding_magic_links
            SET used_at = now()
            WHERE token_hash = ?
              AND used_at IS NULL
              AND purpose = ?
              AND landing = ?
              AND expires_at >= now()
            RETURNING id
            """,
            [row[0], YOUTUBE_CONNECT_TOKEN_PURPOSE, YOUTUBE_CONNECT_TOKEN_LANDING],
        ).fetchone()
        assert first_use is not None
        assert second_use is None

        conn.execute(
            """
            INSERT INTO onboarding_magic_links (
                token_hash, recipient_email, user_id, autopilot_lead_id,
                purpose, landing, expires_at
            ) VALUES ('expired','lead@example.com','user-1','lead-1',?, ?, now() - interval '1 minute')
            """,
            [YOUTUBE_CONNECT_TOKEN_PURPOSE, YOUTUBE_CONNECT_TOKEN_LANDING],
        )
        conn.execute(
            """
            INSERT INTO onboarding_magic_links (
                token_hash, recipient_email, user_id, autopilot_lead_id,
                purpose, landing, expires_at
            ) VALUES ('wrong-purpose','lead@example.com','user-1','lead-1','onboarding', ?, now() + interval '1 hour')
            """,
            [YOUTUBE_CONNECT_TOKEN_LANDING],
        )
        invalid_count = conn.execute(
            """
            SELECT COUNT(*)
            FROM onboarding_magic_links
            WHERE token_hash IN ('expired', 'wrong-purpose')
              AND used_at IS NULL
              AND purpose = ?
              AND landing = ?
              AND expires_at >= now()
            """,
            [YOUTUBE_CONNECT_TOKEN_PURPOSE, YOUTUBE_CONNECT_TOKEN_LANDING],
        ).fetchone()[0]
        assert invalid_count == 0
    finally:
        raw_conn.rollback()
        conn.close()
