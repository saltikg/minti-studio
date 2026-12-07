import json

import duckdb

from app.video_shorts.routes import channels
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


def test_recent_short_card_signs_physical_storage_key(monkeypatch):
    visible_row = (
        "1_source_v8212.mp4",
        "Rendered Short",
        "created",
        "not_ready",
        None,
        None,
        None,
        None,
        None,
        None,
        8212,
        "short:1_source_v8212.mp4",
        "/srv/app/video_shorts/static/shorts/1_source_v8212.mp4",
    )
    captured = {}

    class _EmptyRows:
        @staticmethod
        def fetchall():
            return []

    class _Connection:
        @staticmethod
        def execute(*_args, **_kwargs):
            return _EmptyRows()

    def _storage_location(reference):
        assert reference == visible_row[12]
        return {"storage_key": "shorts/1_source_v8212.mp4"}

    def _media_urls(*_args, storage_file_key="", **_kwargs):
        captured["storage_file_key"] = storage_file_key
        return "https://media.example/short.mp4", ""

    monkeypatch.setattr(channels, "_visible_short_rows", lambda *_args: [visible_row])
    monkeypatch.setattr(channels.tenant_media, "storage_location", _storage_location)
    monkeypatch.setattr(channels, "_short_card_media_urls", _media_urls)
    monkeypatch.setattr(channels, "url_for", lambda *_args, **_kwargs: "/editor/8212")

    cards, has_more = channels._load_recent_short_cards(
        _Connection(),
        "user-1",
        "brand-1",
        "America/Los_Angeles",
        limit=20,
    )

    assert has_more is False
    assert cards[0]["video_url"] == "https://media.example/short.mp4"
    assert captured["storage_file_key"] == "shorts/1_source_v8212.mp4"
