import json

import duckdb

from app.video_shorts.routes.channels import _my_videos_lead_source_visibility_clause


def _visibility_db():
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE youtube_videos (id BIGINT, channel_id BIGINT)")
    conn.execute("CREATE TABLE youtube_channels (channel_id BIGINT, channel_url VARCHAR)")
    conn.execute(
        """
        CREATE TABLE autopilot_leads (
            id VARCHAR,
            first_video_id BIGINT,
            user_id VARCHAR,
            converted_at TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE short_share_links (
            id BIGINT,
            autopilot_lead_id VARCHAR
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE user_events (
            event_name VARCHAR,
            metadata JSON
        )
        """
    )
    conn.execute("CREATE TABLE discovery_leads (promoted_source_video_id BIGINT)")
    conn.execute("CREATE TABLE shorts_render_jobs (payload_json JSON)")
    conn.execute("INSERT INTO youtube_videos VALUES (7959, 99)")
    conn.execute("INSERT INTO youtube_channels VALUES (99, 'https://youtube.com/channel/test')")
    conn.execute("INSERT INTO autopilot_leads VALUES ('lead-1', 7959, 'user-1', NULL)")
    conn.execute("INSERT INTO short_share_links VALUES (423, 'lead-1')")
    conn.execute("INSERT INTO discovery_leads VALUES (7959)")
    conn.execute(
        "INSERT INTO shorts_render_jobs VALUES (?)",
        [json.dumps({"video_pk": "7959", "job_origin": "discovery_demo"})],
    )
    return conn


def _visible_video_ids(conn):
    clause = _my_videos_lead_source_visibility_clause(conn)
    return [
        row[0]
        for row in conn.execute(
            f"""
            SELECT v.id
            FROM youtube_videos v
            LEFT JOIN youtube_channels c ON c.channel_id = v.channel_id
            WHERE {clause}
            """
        ).fetchall()
    ]


def _record_yes(conn, *, is_internal=False, is_bot=False):
    conn.execute(
        "INSERT INTO user_events VALUES ('share_yes_intent', ?)",
        [
            json.dumps(
                {
                    "share_link_id": "423",
                    "is_internal": is_internal,
                    "is_bot": is_bot,
                }
            )
        ],
    )


def test_unconverted_lead_without_yes_stays_hidden():
    with _visibility_db() as conn:
        assert _visible_video_ids(conn) == []


def test_unconverted_lead_with_external_yes_is_visible():
    with _visibility_db() as conn:
        _record_yes(conn)
        assert _visible_video_ids(conn) == [7959]


def test_unconverted_lead_with_internal_only_yes_stays_hidden():
    with _visibility_db() as conn:
        _record_yes(conn, is_internal=True)
        assert _visible_video_ids(conn) == []


def test_converted_lead_is_visible_without_yes():
    with _visibility_db() as conn:
        conn.execute("UPDATE autopilot_leads SET converted_at = CURRENT_TIMESTAMP")
        assert _visible_video_ids(conn) == [7959]
