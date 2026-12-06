import duckdb

from app.video_shorts.routes import channels, generation


def _visibility_db():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE short_share_links (
            id BIGINT, generated_video_id BIGINT, token VARCHAR,
            recipient_name VARCHAR, recipient_email VARCHAR, language VARCHAR,
            trial_days INTEGER, autopilot_lead_id VARCHAR
        );
        CREATE TABLE shorts_generated_videos (
            id BIGINT, clip_filename VARCHAR, generated_title VARCHAR,
            user_id VARCHAR, brand_id VARCHAR, source_video_id VARCHAR,
            storage_file_key VARCHAR, generation_status VARCHAR,
            share_token VARCHAR, created_at TIMESTAMP, raw_plan_entry_json JSON
        );
        CREATE TABLE shorts_storage_assets (
            file_key VARCHAR, user_id VARCHAR, brand_id VARCHAR,
            status VARCHAR, size_bytes BIGINT
        );
        CREATE TABLE shorts_brands (id VARCHAR, owner_user_id VARCHAR);
        CREATE TABLE youtube_videos (
            video_id VARCHAR, title VARCHAR, owner_user_id VARCHAR,
            brand_id VARCHAR, deleted_at TIMESTAMP
        );
        CREATE TABLE autopilot_leads (id VARCHAR, user_id VARCHAR, brand_id VARCHAR);
        """
    )
    conn.execute("INSERT INTO shorts_brands VALUES ('brand-1', 'user-1')")
    conn.execute("INSERT INTO youtube_videos VALUES ('source-1', 'Source', 'user-1', 'brand-1', NULL)")
    conn.execute("INSERT INTO youtube_videos VALUES ('source-2', 'Other', 'user-1', 'brand-1', NULL)")
    conn.execute("INSERT INTO autopilot_leads VALUES ('lead-1', 'user-1', 'brand-1')")
    conn.execute("INSERT INTO short_share_links VALUES (423, 1, 'token-1', 'Lead', 'lead@example.com', 'EN', 30, 'lead-1')")
    conn.executemany(
        "INSERT INTO shorts_generated_videos VALUES (?, ?, ?, 'user-1', 'brand-1', ?, ?, ?, NULL, ?, '{}')",
        [
            (1, "deleted.mp4", "Deleted hero", "source-1", None, "created", "2026-01-01 00:00:00"),
            (2, "ready.mp4", "Ready fallback", "source-1", "short:ready.mp4", "created", "2026-01-02 00:00:00"),
            (3, "failed.mp4", "Failed", "source-1", "short:failed.mp4", "failed", "2026-01-03 00:00:00"),
            (4, "processing.mp4", "Not ready", "source-1", "short:processing.mp4", "processing", "2026-01-04 00:00:00"),
            (5, "other.mp4", "Other source", "source-2", "short:other.mp4", "created", "2026-01-05 00:00:00"),
            (6, "ready-2.mp4", "Second ready", "source-1", "short:ready-2.mp4", "created", "2026-01-06 00:00:00"),
        ],
    )
    conn.executemany(
        "INSERT INTO shorts_storage_assets VALUES (?, 'user-1', 'brand-1', 'active', 100)",
        [
            ("short:ready.mp4",),
            ("short:failed.mp4",),
            ("short:processing.mp4",),
            ("short:other.mp4",),
            ("short:ready-2.mp4",),
        ],
    )
    return conn


def test_deleted_hero_falls_back_and_watch_count_excludes_unavailable(monkeypatch):
    conn = _visibility_db()
    monkeypatch.setattr(generation, "_short_share_links_ready", lambda _conn: True)
    try:
        shared_short = generation._load_shared_short_row(conn, "token-1")
        assert shared_short["generated_video_id"] == "2"
        assert shared_short["clip_title"] == "Ready fallback"
        assert shared_short["source_video_id"] == "source-1"
        assert generation._count_additional_lead_shorts(conn, shared_short=shared_short) == 1
    finally:
        conn.close()


def test_ready_anchor_wins_over_earlier_short(monkeypatch):
    conn = _visibility_db()
    monkeypatch.setattr(generation, "_short_share_links_ready", lambda _conn: True)
    try:
        conn.execute("UPDATE short_share_links SET generated_video_id = 6 WHERE id = 423")
        shared_short = generation._load_shared_short_row(conn, "token-1")
        assert shared_short["generated_video_id"] == "6"
        assert shared_short["clip_title"] == "Second ready"
    finally:
        conn.close()


def test_lead_feed_excludes_deleted_failed_not_ready_and_other_source():
    conn = _visibility_db()
    try:
        rows = channels._load_ready_lead_feed_rows(
            conn,
            user_id="user-1",
            brand_id="brand-1",
            share_link_id="423",
        )
        assert [row[0] for row in rows] == [2, 6]
    finally:
        conn.close()
