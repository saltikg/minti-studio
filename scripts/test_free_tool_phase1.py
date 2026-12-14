#!/usr/bin/env python3
"""Technical checks for free-tool guest Phase 1."""

from __future__ import annotations

import os
import re
import sys
import tempfile
import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

tmp_dir = tempfile.TemporaryDirectory()
db_path = Path(tmp_dir.name) / "free_tool_phase1.duckdb"
os.environ["VIDEO_SHORTS_DB_BACKEND"] = "duckdb"
os.environ["VIDEO_SHORTS_DB"] = str(db_path)
os.environ["SECRET_KEY"] = "test-secret"
os.environ["FREE_TOOL_ENABLED"] = "0"
os.environ["FREE_TOOL_PREVIEW_TOKEN"] = "preview-secret"
os.environ.setdefault("TURNSTILE_SITE_KEY", "test-site-key")
os.environ.setdefault("TURNSTILE_SECRET_KEY", "test-secret-key")

from werkzeug.security import generate_password_hash

from app import create_app
from app.video_shorts.routes import auth as auth_routes
from app.video_shorts.routes import free_tool
from app.video_shorts.services.db import get_db, table_columns
from app.video_shorts.services import blog_articles as blog_articles_service
from app.video_shorts.services.render_jobs import GUEST_JOB_ORIGIN, JOBS_TABLE
from scripts.update_ai_video_clipping_tools_comparison import OLD_SLUG, TARGET_SLUG


def _ensure_minimal_video_tables() -> None:
    conn = get_db()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_channels (
                channel_id INTEGER PRIMARY KEY,
                channel_name VARCHAR,
                channel_url VARCHAR,
                notes VARCHAR,
                owner_user_id VARCHAR,
                youtube_channel_id VARCHAR,
                is_active BOOLEAN,
                brand_id VARCHAR
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shorts_storage_plans (
                plan_id VARCHAR PRIMARY KEY,
                label VARCHAR NOT NULL,
                quota_bytes BIGINT NOT NULL,
                sort_order INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE SEQUENCE IF NOT EXISTS youtube_videos_id_seq START 1
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_videos (
                id INTEGER PRIMARY KEY DEFAULT nextval('youtube_videos_id_seq'),
                channel_id INTEGER,
                video_id VARCHAR,
                title VARCHAR,
                published_at TIMESTAMP,
                thumbnail_url VARCHAR,
                fetch_transcript BOOLEAN,
                duration_seconds DOUBLE,
                view_count BIGINT,
                like_count BIGINT,
                comment_count BIGINT,
                video_url VARCHAR,
                owner_user_id VARCHAR,
                brand_id VARCHAR,
                download_status VARCHAR,
                transcript_status VARCHAR,
                subtitle_style VARCHAR
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS youtube_transcripts (
                video_id VARCHAR PRIMARY KEY,
                full_text TEXT,
                segments_json TEXT,
                whisper_segments_json TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shorts_transcript_overrides (
                video_pk BIGINT PRIMARY KEY,
                full_text TEXT NOT NULL,
                segments_json TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS shorts_video_legacy_owners (
                youtube_id VARCHAR PRIMARY KEY,
                video_pk BIGINT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS autopilot_leads (
                id VARCHAR PRIMARY KEY,
                creator_name VARCHAR,
                recipient_name VARCHAR,
                creator_email VARCHAR
            )
            """
        )
        conn.execute("ALTER TABLE shorts_storage_plans ADD COLUMN IF NOT EXISTS render_priority INTEGER DEFAULT 0")
        conn.execute("ALTER TABLE shorts_storage_plans ADD COLUMN IF NOT EXISTS max_concurrent_jobs INTEGER DEFAULT 1")
        conn.commit()
    finally:
        conn.close()


def _patch_free_tool() -> None:
    from app.video_shorts.routes import generation

    free_tool._verify_turnstile_or_fail = lambda: True
    auth_routes._verify_turnstile_or_fail = lambda: True
    generation.build_auto_suggest_render_status_payload = lambda video_pk, current_user: (
        {
            "success": True,
            "pending": True,
            "clip_count": 0,
            "active_render_count": 0,
            "selected_rendered_plan_index": "",
        },
        200,
    )
    free_tool.fetch_video_metadata = lambda video_id: {
        "video_id": video_id,
        "title": f"Video {video_id}",
        "thumbnail_url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "duration_seconds": 600,
        "channel_title": "Test Channel",
        "channel_id": "channel-1",
    }


def _post_video(client, url: str = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"):
    return client.post(
        "/tools/youtube-to-shorts",
        data={"video_url": url, "cf-turnstile-response": "ok"},
        follow_redirects=False,
    )


def main() -> None:
    _ensure_minimal_video_tables()
    app = create_app()
    app.config["TESTING"] = True
    app.secret_key = "test-secret"
    _patch_free_tool()
    client = app.test_client()

    disabled = client.get("/tools/youtube-to-shorts")
    assert disabled.status_code == 404, disabled.status_code

    preview = client.get("/tools/youtube-to-shorts?preview=preview-secret")
    assert preview.status_code == 200, preview.status_code
    page_html = preview.get_data(as_text=True)
    assert "<title>Free YouTube Clip Maker: Turn Videos into Shorts | MintiStudio</title>" in page_html
    assert '<meta name="description" content="Free YouTube clip maker. Paste a link and AI finds the best moments, adds captions and makes vertical Shorts. Free to try, no sign-up to start.">' in page_html
    assert '<h1>Free YouTube Clip Maker</h1>' in page_html
    assert '<link rel="canonical" href="https://mintistudio.com/tools/youtube-to-shorts">' in page_html
    assert '<meta name="robots" content="index, follow">' in page_html
    assert "How this YouTube clip maker works" in page_html
    assert "Who it's for" in page_html
    assert "Is this YouTube clip maker free?" in page_html
    assert "Free to try, no sign-up to start." in page_html
    assert "Videos up to 30 min · no sign-up to start" in page_html
    assert "Try it without registration." not in page_html
    json_ld_blocks = re.findall(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', page_html, re.DOTALL)
    faq_schema = next(payload for payload in map(json.loads, json_ld_blocks) if payload.get("@type") == "FAQPage")
    assert len(faq_schema["mainEntity"]) == 5

    service_page = client.get("/services/short-form-video-editing")
    assert service_page.status_code == 200, service_page.status_code
    service_html = service_page.get_data(as_text=True)
    assert "<title>Short Form Video Editing Service | Done-for-You Shorts | Minti Studio</title>" in service_html
    assert "Turn your long videos into ready-to-review Shorts with Minti Studio&#39;s done-for-you short form video editing service." in service_html
    assert service_html.count("<h1") == 1
    assert '<html lang="en">' in service_html
    assert "<h1>Done-for-You Short Form Video Editing</h1>" in service_html
    assert "How the short form video editing service works" in service_html
    assert "The production steps between recording and publishing" in service_html
    assert "Done for you does not mean published without review" in service_html
    assert '<link rel="canonical" href="https://mintistudio.com/services/short-form-video-editing">' in service_html
    assert '<meta name="robots" content="index, follow">' in service_html
    assert '<meta property="og:url" content="https://mintistudio.com/services/short-form-video-editing">' in service_html
    assert 'href="/video_shorts/register?intent=autopilot&amp;tier=15"' in service_html
    assert 'href="/tools/youtube-to-shorts"' in service_html
    assert "/video_shorts/blog/done-for-you-vs-diy-video-clipping/" in service_html
    assert '"@type": "Service"' in service_html

    os.environ["FREE_TOOL_ENABLED"] = "1"
    blog_articles_service.list_published_blog_articles = lambda limit=None: [
        {
            "slug": TARGET_SLUG,
            "content_updated_at": datetime(2026, 10, 31, 18, 45, tzinfo=timezone.utc),
            "published_at": datetime(2026, 10, 7, 13, 0, tzinfo=timezone.utc),
        }
    ]
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200, sitemap.status_code
    sitemap_text = sitemap.get_data(as_text=True)
    assert "2026-11-06" not in sitemap_text
    sitemap_root = ET.fromstring(sitemap.data)
    sitemap_ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    sitemap_entries = {}
    for url_node in sitemap_root.findall("sm:url", sitemap_ns):
        loc_node = url_node.find("sm:loc", sitemap_ns)
        assert loc_node is not None and loc_node.text
        assert loc_node.text not in sitemap_entries, f"duplicate sitemap URL: {loc_node.text}"
        lastmod_node = url_node.find("sm:lastmod", sitemap_ns)
        sitemap_entries[loc_node.text] = lastmod_node.text if lastmod_node is not None else None

    free_tool_url = "https://mintistudio.com/tools/youtube-to-shorts"
    free_tool_tr_url = "https://mintistudio.com/tr/araclar/youtube-shorts"
    service_url = "https://mintistudio.com/services/short-form-video-editing"
    comparison_url = f"https://mintistudio.com/video_shorts/blog/{TARGET_SLUG}/"
    assert sitemap_entries[free_tool_url] == "2026-12-02"
    assert sitemap_entries[free_tool_tr_url] is None
    assert sitemap_entries[service_url] is None
    assert sitemap_entries[comparison_url] == "2026-10-31T18:45:00+00:00"
    assert f"https://mintistudio.com/video_shorts/blog/{OLD_SLUG}/" not in sitemap_entries
    robots = client.get("/robots.txt")
    assert robots.status_code == 200, robots.status_code
    robots_text = robots.get_data(as_text=True)
    assert "Sitemap: https://mintistudio.com/sitemap.xml" in robots_text
    assert "Disallow: /tools/" not in robots_text
    assert "Disallow: /services/" not in robots_text
    turkish_page = client.get("/tr/araclar/youtube-shorts")
    assert turkish_page.status_code == 200, turkish_page.status_code
    assert '<html lang="tr">' in turkish_page.get_data(as_text=True)
    os.environ["FREE_TOOL_ENABLED"] = "0"

    attributed_client = app.test_client()
    ignored_lid = attributed_client.get(
        "/tools/youtube-to-shorts?preview=preview-secret&utm_source=badsource&lid=missing",
        headers={"Referer": "https://example.com/free-tools"},
    )
    assert ignored_lid.status_code == 200, ignored_lid.status_code
    landing_event = attributed_client.post(
        "/tools/youtube-to-shorts/event",
        json={"event": "free_tool_landing_view", "locale": "en", "path": "/tools/youtube-to-shorts"},
    )
    assert landing_event.status_code == 200, landing_event.status_code
    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT metadata
            FROM user_events
            WHERE event_name = 'free_tool_landing_view'
              AND metadata::VARCHAR LIKE '%badsource%'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()
        ignored_metadata = json.loads(row[0] or "{}")
        assert ignored_metadata.get("utm_source") == "badsource", ignored_metadata
        assert "lead_id" not in ignored_metadata, ignored_metadata
        assert ignored_metadata.get("session_id"), ignored_metadata
        assert ignored_metadata.get("referrer") == "https://example.com/free-tools", ignored_metadata
    finally:
        conn.close()

    free_tool.fetch_video_metadata = lambda video_id: {
        "video_id": video_id,
        "title": "Long Video",
        "duration_seconds": 31 * 60,
        "channel_id": "channel-long",
    }
    too_long = _post_video(client)
    assert too_long.status_code == 200
    assert b"30 min" in too_long.data
    conn = get_db()
    try:
        job_count = 0
        if table_columns(conn, JOBS_TABLE):
            job_count = conn.execute(f"SELECT COUNT(*) FROM {JOBS_TABLE}").fetchone()[0]
        assert int(job_count or 0) == 0, job_count
    finally:
        conn.close()

    free_tool.fetch_video_metadata = lambda video_id: {
        "video_id": video_id,
        "title": "Short Video",
        "duration_seconds": 600,
        "channel_id": "channel-short",
        "thumbnail_url": "https://example.com/thumb.jpg",
    }
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO autopilot_leads (id, creator_name, recipient_name, creator_email)
            VALUES ('lead-test-1', 'Creator', 'Alex', 'alex@example.com')
            """
        )
        conn.commit()
    finally:
        conn.close()
    client = app.test_client()
    attributed = client.get(
        "/tools/youtube-to-shorts?preview=preview-secret&utm_source=outreach&utm_medium=email&utm_campaign=followup&lid=lead-test-1"
    )
    assert attributed.status_code == 200, attributed.status_code
    first = _post_video(client)
    assert first.status_code == 200, first.status_code
    assert b"free-tool-processing-card" in first.data
    assert b'"name": "free_tool_generate"' in first.data
    refreshed = client.get("/tools/youtube-to-shorts")
    assert b'"name": "free_tool_generate"' not in refreshed.data
    conn = get_db()
    try:
        guests = conn.execute(
            "SELECT id, COALESCE(guest_video_count, 0) FROM shorts_users WHERE COALESCE(is_guest, FALSE) = TRUE"
        ).fetchall()
        assert len(guests) == 1, guests
        guest_id = str(guests[0][0])
        assert int(guests[0][1] or 0) == 1, guests
        brands = conn.execute(
            "SELECT id FROM shorts_brands WHERE owner_user_id = ?",
            [guest_id],
        ).fetchall()
        assert len(brands) == 1, brands
        jobs = conn.execute(
            f"SELECT type, status, user_id, payload_json FROM {JOBS_TABLE} WHERE user_id = ?",
            [guest_id],
        ).fetchall()
        assert len(jobs) == 1, jobs
        payload = json.loads(jobs[0][3] or "{}")
        assert jobs[0][0] == "ingest_youtube", jobs
        assert jobs[0][1] == "queued", jobs
        assert payload.get("job_origin") == GUEST_JOB_ORIGIN, payload
        event_row = conn.execute(
            """
            SELECT metadata
            FROM user_events
            WHERE event_name = 'free_tool_submit'
            ORDER BY created_at DESC
            LIMIT 1
            """
        ).fetchone()
        submit_metadata = json.loads(event_row[0] or "{}")
        assert submit_metadata.get("utm_source") == "outreach", submit_metadata
        assert submit_metadata.get("utm_medium") == "email", submit_metadata
        assert submit_metadata.get("utm_campaign") == "followup", submit_metadata
        assert submit_metadata.get("lead_id") == "lead-test-1", submit_metadata
        assert submit_metadata.get("video_title") == "Short Video", submit_metadata
        quick_session = conn.execute(
            "SELECT id, video_pk FROM shorts_quick_sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
            [guest_id],
        ).fetchone()
        assert quick_session and quick_session[1], quick_session
    finally:
        conn.close()
    status = client.get(f"/tools/youtube-to-shorts/status/{int(quick_session[1])}?session_id={quick_session[0]}")
    assert status.status_code == 200, status.data[:200]
    status_json = status.get_json()
    assert status_json["ok"] is True
    assert status_json["fallback_url"].startswith("/video_shorts/generate/")
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO youtube_videos (
                id, channel_id, video_id, title, duration_seconds, owner_user_id,
                brand_id, download_status, transcript_status
            )
            VALUES (9999, NULL, 'other-video', 'Other Video', 120, 'other-user', NULL, 'downloaded', 'done')
            """
        )
        conn.commit()
    finally:
        conn.close()
    forbidden_status = client.get("/tools/youtube-to-shorts/status/9999")
    assert forbidden_status.status_code == 403, forbidden_status.data[:200]

    second = _post_video(client, "https://www.youtube.com/watch?v=ScMzIvxBSi4")
    assert second.status_code in {302, 303}, second.status_code
    assert "/video_shorts/register" in second.headers["Location"]
    assert "action=new_video" in second.headers["Location"]

    my_videos = client.get("/video_shorts/my-videos")
    assert my_videos.status_code in {302, 303}
    assert my_videos.headers["Location"].endswith("/tools/youtube-to-shorts")

    json_forbidden = client.post("/video_shorts/api/generated-shorts/share-link", json={})
    assert json_forbidden.status_code == 403
    assert json_forbidden.get_json()["success"] is False

    conn = get_db()
    try:
        guest_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO shorts_users (
                id, username, email, password_hash, name, role, email_verified,
                is_guest, guest_created_at, guest_video_count, guest_render_count
            )
            VALUES (?, ?, ?, ?, 'Guest Login', 'member', TRUE, TRUE, now(), 0, 0)
            """,
            [guest_id, "guest@example.com", "guest@example.com", generate_password_hash("password123")],
        )
        conn.commit()
    finally:
        conn.close()

    login_attempt = client.post(
        "/video_shorts/login",
        data={"username": "guest@example.com", "password": "password123", "cf-turnstile-response": "ok"},
    )
    assert login_attempt.status_code == 200
    assert b"Account not found" in login_attempt.data

    print("free_tool_phase1: PASS")
    print("landing_disabled=404 preview=200 long_video_rejected_before_enqueue=ok")
    print("public_alias_post_guest_brand_ingest_origin_processing_state=ok")
    print("second_video_redirect=ok guest_allowlist=ok guest_login_blocked=ok")


if __name__ == "__main__":
    try:
        main()
    finally:
        tmp_dir.cleanup()
