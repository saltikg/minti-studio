from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
from flask import Flask, g
from werkzeug.exceptions import Forbidden

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes import generation
from app.video_shorts.services.admin_scheduled_shorts import (
    filter_scheduled_shorts,
    load_scheduled_shorts,
)
from app.video_shorts.services.social_schedule_mutations import cancel_pending_social_schedules


NOW = datetime(2026, 11, 2, 16, 0, tzinfo=timezone.utc)


def _database():
    conn = duckdb.connect(":memory:")
    statements = (
        "CREATE TABLE shorts_users (id VARCHAR, service_mode VARCHAR, email VARCHAR)",
        "CREATE TABLE shorts_brands (id VARCHAR, name VARCHAR, owner_user_id VARCHAR)",
        "CREATE TABLE autopilot_leads (user_id VARCHAR, brand_id VARCHAR, converted_at TIMESTAMP)",
        "CREATE TABLE youtube_videos (id INTEGER, owner_user_id VARCHAR, brand_id VARCHAR, video_id VARCHAR, title VARCHAR, thumbnail_url VARCHAR)",
        "CREATE TABLE shorts_generated_videos (id BIGINT, user_id VARCHAR, brand_id VARCHAR, clip_filename VARCHAR, output_filename VARCHAR)",
        "CREATE TABLE youtube_oauth_tokens_v2 (user_id VARCHAR, youtube_channel_id VARCHAR, channel_title VARCHAR)",
        "CREATE TABLE instagram_oauth_tokens (user_id VARCHAR, instagram_business_account_id VARCHAR, instagram_username VARCHAR)",
        "CREATE TABLE facebook_page_tokens (user_id VARCHAR, page_id VARCHAR, page_name VARCHAR)",
        "CREATE TABLE shorts_youtube_schedules (id VARCHAR, user_id VARCHAR, brand_id VARCHAR, expected_youtube_channel_id VARCHAR, payload_json VARCHAR, status VARCHAR, publish_at TIMESTAMP, youtube_video_id VARCHAR, updated_at TIMESTAMP)",
        "CREATE TABLE shorts_instagram_queue (id VARCHAR, user_id VARCHAR, brand_id VARCHAR, video_id VARCHAR, plan_index VARCHAR, clip_filename VARCHAR, plan_title VARCHAR, instagram_business_account_id VARCHAR, instagram_username VARCHAR, media_type VARCHAR, status VARCHAR, publish_at VARCHAR, published_at VARCHAR, instagram_media_id VARCHAR, permalink VARCHAR, updated_at TIMESTAMP)",
        "CREATE TABLE shorts_facebook_queue (id VARCHAR, user_id VARCHAR, brand_id VARCHAR, video_id VARCHAR, plan_index VARCHAR, clip_filename VARCHAR, plan_title VARCHAR, page_id VARCHAR, page_name VARCHAR, media_type VARCHAR, status VARCHAR, publish_at VARCHAR, published_at VARCHAR, facebook_video_id VARCHAR, permalink VARCHAR, updated_at TIMESTAMP)",
    )
    for statement in statements:
        conn.execute(statement)
    conn.execute("INSERT INTO shorts_users VALUES ('customer', 'autopilot', 'customer@example.com'), ('admin', 'studio', 'admin@example.com')")
    conn.execute("INSERT INTO shorts_brands VALUES ('customer-brand', 'Customer Brand', 'customer'), ('admin-brand', 'Hoca', 'admin')")
    conn.execute("INSERT INTO autopilot_leads VALUES ('customer', 'customer-brand', '2026-10-01')")
    conn.execute("INSERT INTO youtube_videos VALUES (1, 'customer', 'customer-brand', 'source-1', 'Source one', 'https://img/one.jpg'), (2, 'admin', 'admin-brand', 'source-2', 'Source two', '')")
    conn.execute("INSERT INTO shorts_generated_videos VALUES (101, 'customer', 'customer-brand', 'clip.mp4', 'clip.mp4'), (102, 'customer', 'customer-brand', 'clip-2.mp4', 'clip-2.mp4'), (201, 'admin', 'admin-brand', 'admin.mp4', 'admin.mp4')")
    conn.execute("INSERT INTO youtube_oauth_tokens_v2 VALUES ('customer::customer-brand', 'yt-customer', 'Customer YouTube'), ('admin::admin-brand', 'yt-admin', 'Hoca YouTube')")
    conn.execute("INSERT INTO instagram_oauth_tokens VALUES ('customer::customer-brand', 'ig-current', 'customer.ig')")
    conn.execute("INSERT INTO facebook_page_tokens VALUES ('customer::customer-brand', 'fb-customer', 'Customer Facebook')")
    conn.execute(
        "INSERT INTO shorts_youtube_schedules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            'yt-upcoming', 'customer', 'customer-brand', 'yt-customer',
            '{"video_pk": 1, "plan_index": "1", "filename": "clip.mp4", "title": "YouTube short"}', 'pending',
            datetime(2026, 11, 2, 18, 0), None, datetime(2026, 11, 2, 15, 0),
        ],
    )
    conn.execute(
        "INSERT INTO shorts_youtube_schedules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            'yt-admin', 'admin', 'admin-brand', 'yt-admin',
            '{"video_pk": 2, "plan_index": "1", "filename": "admin.mp4", "title": "Admin short"}', 'pending',
            datetime(2026, 11, 2, 19, 0), None, datetime(2026, 11, 2, 15, 0),
        ],
    )
    conn.execute(
        "INSERT INTO shorts_instagram_queue VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            'ig-mismatch', 'customer', 'customer-brand', 'source-1', '1', 'clip.mp4',
            'Instagram short', 'ig-old', 'customer.ig', 'reel', 'pending',
            datetime(2026, 11, 2, 17, 0), None, None, None, datetime(2026, 11, 2, 15, 0),
        ],
    )
    conn.execute(
        "INSERT INTO shorts_facebook_queue VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            'fb-published', 'customer', 'customer-brand', 'source-1', '2', 'clip-2.mp4',
            'Facebook short', 'fb-customer', 'Customer Facebook', 'reel', 'published',
            datetime(2026, 10, 30, 17, 0), datetime(2026, 10, 30, 17, 5),
            'fb-video', 'https://facebook.example/post', datetime(2026, 10, 30, 17, 5),
        ],
    )
    return conn


def test_admin_schedule_data_is_read_only_filtered_and_sorted():
    conn = _database()
    items = load_scheduled_shorts(conn, now=NOW)
    default = filter_scheduled_shorts(items, include_all_brands=False)
    all_brands = filter_scheduled_shorts(items, include_all_brands=True)

    assert len(default["upcoming"]) == 1
    assert len(default["published"]) == 1
    assert {post["id"] for post in default["upcoming"][0]["platforms"]} == {"ig-mismatch", "yt-upcoming"}
    assert [post["id"] for post in default["published"][0]["platforms"]] == ["fb-published"]
    assert default["upcoming_count"] == 1
    assert default["upcoming_post_count"] == 2
    assert default["published_count"] == 1
    assert default["published_post_count"] == 1
    assert default["problem_count"] == 0
    assert default["upcoming"][0]["is_mismatch"] is True
    assert default["upcoming"][0]["platforms"][0]["channel_name"] == "Customer YouTube"
    assert default["upcoming"][0]["publish_time_label"] == "Mon Nov 2, 9:00 AM"
    assert default["upcoming"][0]["has_time_mismatch"] is True
    assert default["upcoming"][0]["time_summary"] == [
        {"platform": "youtube", "label": "Mon 2"},
        {"platform": "instagram", "label": "Mon 2"},
    ]
    posts = {post["platform"]: post for post in default["upcoming"][0]["platforms"]}
    assert posts["youtube"]["youtube_locked"] is True
    assert posts["youtube"]["is_editable"] is False
    assert posts["instagram"]["is_editable"] is True
    assert {post["generated_video_id"] for post in default["week_posts"]} == {"101", "102"}
    assert all_brands["upcoming_count"] == 2
    assert all_brands["upcoming_post_count"] == 3
    assert {row["brand_name"] for row in all_brands["upcoming"]} == {"Customer Brand", "Hoca"}

    instagram = filter_scheduled_shorts(items, include_all_brands=False, platform="instagram")
    assert instagram["upcoming_count"] == 1
    assert {post["platform"] for post in instagram["upcoming"][0]["platforms"]} == {"youtube", "instagram"}
    assert {post["platform"] for post in instagram["week_posts"]} == {"instagram"}
    assert {post["platform"] for post in instagram["calendar_all_posts"]} == {"youtube", "instagram"}


def test_customer_schedule_loader_is_sql_scoped_to_one_owner_and_brand():
    conn = _database()

    customer_items = load_scheduled_shorts(
        conn,
        now=NOW,
        owner_user_id="customer",
        brand_id="customer-brand",
        display_tz=ZoneInfo("America/New_York"),
    )
    other_brand_items = load_scheduled_shorts(
        conn,
        now=NOW,
        owner_user_id="admin",
        brand_id="admin-brand",
    )

    assert {item["brand_id"] for item in customer_items} == {"customer-brand"}
    assert {item["owner_user_id"] for item in customer_items} == {"customer"}
    assert {
        post["id"] for item in customer_items for post in item["platforms"]
    } == {"yt-upcoming", "ig-mismatch", "fb-published"}
    assert customer_items[0]["publish_time_label"].endswith("12:00 PM")
    assert {item["brand_id"] for item in other_brand_items} == {"admin-brand"}
    assert {
        post["id"] for item in other_brand_items for post in item["platforms"]
    } == {"yt-admin"}


def test_different_platform_days_stay_distinct_in_week_and_list_summary():
    conn = _database()
    conn.execute(
        "UPDATE shorts_instagram_queue SET publish_at = ? WHERE id = 'ig-mismatch'",
        [datetime(2026, 11, 3, 17, 0)],
    )
    page = filter_scheduled_shorts(
        load_scheduled_shorts(conn, now=NOW),
        include_all_brands=False,
    )

    row = page["upcoming"][0]
    assert row["has_time_mismatch"] is True
    assert row["time_summary"] == [
        {"platform": "youtube", "label": "Mon 2"},
        {"platform": "instagram", "label": "Tue 3"},
    ]
    post_dates = {
        post["platform"]: post["publish_at_iso"][:10]
        for post in page["week_posts"]
        if post["platform"] in {"youtube", "instagram"}
    }
    assert post_dates == {"youtube": "2026-11-02", "instagram": "2026-11-03"}


def test_calendar_range_includes_old_published_posts_and_filters_in_sql():
    conn = _database()
    conn.execute(
        "UPDATE shorts_facebook_queue SET publish_at = ?, published_at = ? WHERE id = 'fb-published'",
        [datetime(2026, 9, 14, 17, 0), datetime(2026, 9, 14, 17, 5)],
    )

    list_items = load_scheduled_shorts(conn, now=NOW)
    assert all(item["section"] != "published" for item in list_items)

    range_items = load_scheduled_shorts(
        conn,
        now=NOW,
        range_start=datetime(2026, 9, 14, tzinfo=timezone.utc),
        range_end=datetime(2026, 9, 15, tzinfo=timezone.utc),
    )
    page = filter_scheduled_shorts(range_items, include_all_brands=True)

    assert len(range_items) == 1
    assert range_items[0]["section"] == "range"
    assert [post["id"] for post in page["week_posts"]] == ["fb-published"]
    assert page["week_posts"][0]["status_key"] == "published"


def test_problem_filter_preserves_unfiltered_summary_count():
    conn = _database()
    conn.execute("UPDATE shorts_instagram_queue SET status = 'failed' WHERE id = 'ig-mismatch'")
    page = filter_scheduled_shorts(
        load_scheduled_shorts(conn, now=NOW),
        include_all_brands=True,
        problems_only=True,
    )

    assert page["problem_count"] == 1
    assert page["upcoming_count"] == 1
    assert page["published_count"] == 0
    assert all(item["has_failed"] for item in page["upcoming"])


def test_admin_schedule_template_marks_target_mismatch_red():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    conn = _database()
    page_data = filter_scheduled_shorts(
        load_scheduled_shorts(conn, now=NOW),
        include_all_brands=False,
    )
    for row in [*page_data["upcoming"], *page_data["published"]]:
        row["editor_url"] = "/video_shorts/generate/1"
    with app.test_request_context("/video_shorts/admin/scheduled-shorts"):
        html = app.jinja_env.get_template("shorts_admin_scheduled_shorts.html").render(
            vs_current_user={"id": "admin", "role": "admin"},
            vs_admin_new_users_badge_count=0,
            initial_view="month",
            initial_date="2026-11-01",
            **page_data,
        )

    assert 'class="scheduled-row is-mismatch"' in html
    assert ">MISMATCH<" in html
    assert "Published ✓" in html
    assert "Customer YouTube" in html
    assert "customer.ig" in html
    assert "· 2 posts" in html
    assert "Uploaded — manage in YouTube Studio" in html
    assert "✎ Edit" in html
    assert "Unschedule Instagram?" in html
    assert "window.confirm" not in html
    assert 'scheduledPostMutationUrl = "/video_shorts/admin/scheduled-shorts/post"' in html
    assert 'data-view-mode="week"' in html
    assert 'data-view-mode="month"' in html
    assert 'data-view-mode="list"' in html
    assert 'data-problems-toggle' in html
    assert '>All brands</option>' in html
    assert 'scheduledCalendarDataUrl = "/video_shorts/admin/scheduled-shorts/data"' in html
    assert "url.searchParams.set('view', currentMode)" in html
    assert "url.searchParams.set('brand'" in html
    assert "url.searchParams.set('platform'" in html
    assert "url.searchParams.set('date'" in html
    assert "fetchCalendarPosts" in html
    assert "window.addEventListener('popstate'" in html
    assert 'name="scope"' not in html
    assert '>Apply<' not in html
    assert '>Reset<' not in html
    assert "adminScheduledShortsView" in html


def test_customer_calendar_reuses_shared_ui_without_admin_controls():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    conn = _database()
    page_data = filter_scheduled_shorts(
        load_scheduled_shorts(
            conn,
            now=NOW,
            owner_user_id="customer",
            brand_id="customer-brand",
            display_tz=ZoneInfo("America/New_York"),
        ),
        include_all_brands=True,
        brand_id="customer-brand",
    )
    for row in [*page_data["upcoming"], *page_data["published"]]:
        row["editor_url"] = f"/video_shorts/generate/{row['video_pk']}"
    with app.test_request_context("/video_shorts/calendar"):
        html = app.jinja_env.get_template("shorts_admin_scheduled_shorts.html").render(
            vs_current_user={"id": "customer", "role": "member"},
            comments_enabled=False,
            calendar_base_template="vs_base.html",
            calendar_customer_mode=True,
            calendar_time_zone="America/New_York",
            calendar_time_zone_label="Eastern time",
            initial_view="month",
            initial_date="2026-11-02",
            **page_data,
        )

    assert "<h1 class=\"h3 mb-1\">Calendar</h1>" in html
    assert html.count('<div class="scheduled-counter-label">') == 2
    assert "Problems</div>" not in html
    assert 'id="scheduled-brand"' not in html
    assert "Calendar status colors" in html
    assert "Published</span>" in html
    assert "Scheduled</span>" in html
    assert "Failed</span>" not in html
    assert 'calendarCustomerMode = true' in html
    assert 'scheduledCalendarDataUrl = "/video_shorts/calendar/data"' in html
    assert 'scheduledPostMutationUrl = "/video_shorts/youtube/upload_clip"' in html
    assert "/video_shorts/generate/999999/clip/888888/unschedule" in html
    assert 'const initialView = "month"' in html
    assert 'const CALENDAR_TIME_ZONE = "America/New_York"' in html
    assert "Open in editor" in html
    assert 'data-filename="clip.mp4"' in html
    assert "localStorage.getItem" in html
    assert "localStorage.setItem" in html
    assert 'data-week-grid' in html
    assert 'data-month-grid' in html
    assert 'data-week-step="-1"' in html
    assert 'data-this-week' in html
    assert 'data-platform-time hidden' not in html
    assert 'scheduled-time-summary-item' in html
    assert "groupDayPosts" in html
    assert "scheduled-month-more" in html
    assert "post.clip_key" in html
    assert "clipEditorUrls" in html
    assert "url.searchParams.set('clip_id'" in html
    assert "else url.searchParams.set('clip'" in html
    assert "closeCalendarPopovers" in html
    assert "Click a Short to reschedule, unschedule or open it in the editor." in html
    assert "const clipPostsFor" in html
    assert "let calendarAllPosts" in html
    assert "openClipPopover(card, post)" in html
    assert "Open in editor →" in html
    assert "Uploaded to YouTube 🔒" in html
    assert "Manage in YouTube Studio" in html
    assert "renderCalendar(platformPost.clip_key)" in html
    assert "event.key === 'Escape'" in html
    assert "buildPlatformIndicator" in html
    assert "buildPlatformButton" not in html
    assert html.index("<span>Calendar</span>") < html.index("<span>Publishing</span>")


def test_failed_calendar_item_is_neutral_for_customer_and_red_for_admin():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    conn = _database()
    conn.execute("UPDATE shorts_instagram_queue SET status = 'error' WHERE id = 'ig-mismatch'")
    page_data = filter_scheduled_shorts(
        load_scheduled_shorts(conn, now=NOW),
        include_all_brands=False,
    )
    for row in [*page_data["upcoming"], *page_data["published"]]:
        row["editor_url"] = f"/video_shorts/generate/{row['video_pk']}"

    with app.test_request_context("/video_shorts/calendar"):
        customer_html = app.jinja_env.get_template("shorts_admin_scheduled_shorts.html").render(
            vs_current_user={"id": "customer", "role": "member"},
            comments_enabled=False,
            calendar_base_template="vs_base.html",
            calendar_customer_mode=True,
            initial_view="month",
            initial_date="2026-11-02",
            **page_data,
        )
    with app.test_request_context("/video_shorts/admin/scheduled-shorts"):
        admin_html = app.jinja_env.get_template("shorts_admin_scheduled_shorts.html").render(
            vs_current_user={"id": "admin", "role": "admin"},
            vs_admin_new_users_badge_count=0,
            initial_view="month",
            initial_date="2026-11-02",
            **page_data,
        )

    assert 'data-status="not-published"' in customer_html
    assert 'class="scheduled-status not-published">Not published</span>' in customer_html
    assert "scheduled-day-platform.not-published { background: #4b5563; border-color: #9ca3af; }" in customer_html
    assert "if (isCustomerNotPublished(post)) return 'Not published';" in customer_html
    assert "makeElement('div', 'scheduled-week-state', 'Not published')" in customer_html
    assert "Failed</span>" not in customer_html
    assert "✎ Edit" in customer_html
    assert 'data-status="failed"' in admin_html
    assert 'class="scheduled-status failed">Failed</span>' in admin_html
    assert "scheduled-day-platform.failed { background: #b91c1c; border-color: #f87171; }" in admin_html


def test_generate_page_prefers_stable_clip_id_and_keeps_index_fallback():
    template = open(
        "app/video_shorts/templates/generate_short.html",
        encoding="utf-8",
    ).read()

    assert 'params.get("clip_id")' in template
    assert "data-generated-video-id='${escaped}'" in template
    assert "data-plan-index='${escaped}'" in template
    assert "const stableValue = clipId || clip" in template
    assert 'params.delete("clip_id")' in template


def test_shared_social_unschedule_is_tenant_and_platform_scoped():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """CREATE TABLE shorts_instagram_queue (
            id VARCHAR, user_id VARCHAR, brand_id VARCHAR, status VARCHAR,
            status_detail VARCHAR, updated_at VARCHAR
        )"""
    )
    conn.execute(
        "INSERT INTO shorts_instagram_queue VALUES "
        "('target', 'owner', 'brand-a', 'pending', NULL, NULL), "
        "('other-brand', 'owner', 'brand-b', 'pending', NULL, NULL), "
        "('published', 'owner', 'brand-a', 'published', NULL, NULL)"
    )

    cancel_pending_social_schedules(
        conn,
        platform="instagram",
        owner_user_id="owner",
        brand_id="brand-a",
        queue_id="target",
    )

    statuses = dict(conn.execute("SELECT id, status FROM shorts_instagram_queue").fetchall())
    assert statuses == {
        "target": "canceled",
        "other-brand": "pending",
        "published": "published",
    }


def test_admin_schedule_mutation_requires_admin():
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    with app.test_request_context(
        "/video_shorts/admin/scheduled-shorts/post",
        method="POST",
        json={"action": "unschedule", "platform": "instagram", "post_id": "p", "brand_id": "b"},
    ):
        g.vs_current_user = {"id": "member", "role": "member"}
        with pytest.raises(Forbidden):
            generation.admin_scheduled_short_post()


def test_admin_instagram_edit_is_brand_scoped_and_uses_latest_clip(monkeypatch):
    class _Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class _Connection:
        def __init__(self, row):
            self.row = row
            self.calls = []

        def execute(self, sql, params=None):
            self.calls.append((sql, params or []))
            return _Result(self.row)

        def close(self):
            pass

    post_row = (
        "ig-1", "owner", "brand-a", "pending", datetime(2026, 11, 21, 18, 0),
        "source-1", "1", "old.mp4", "caption", "title", "reel",
        "ig-account", "ig-user", "source-1", "yt-short",
    )
    post_conn = _Connection(post_row)
    video_conn = _Connection((1, "source-1"))
    connections = iter([post_conn, video_conn])
    monkeypatch.setattr(generation, "get_db_readonly", lambda: next(connections))
    monkeypatch.setattr(
        generation,
        "_load_plan_entries",
        lambda *_args, **_kwargs: [{"plan_index": 1, "output_filename": "latest.mp4", "title": "Latest"}],
    )
    monkeypatch.setattr(generation, "_short_exists", lambda filename: filename == "latest.mp4")
    calls = []
    monkeypatch.setattr(
        generation,
        "enqueue_instagram_clip",
        lambda **kwargs: calls.append(kwargs) or "ig-1",
    )
    monkeypatch.setattr(
        generation,
        "enqueue_facebook_clip",
        lambda **_kwargs: pytest.fail("Facebook schedule must not change"),
    )
    monkeypatch.setattr(
        generation.youtube_scheduling,
        "schedule_youtube_upload",
        lambda **_kwargs: pytest.fail("YouTube schedule must not change"),
    )
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    with app.test_request_context(
        "/video_shorts/admin/scheduled-shorts/post",
        method="POST",
        json={
            "action": "edit", "platform": "instagram", "post_id": "ig-1",
            "brand_id": "brand-a", "publish_at": "2027-11-22T10:00",
        },
    ):
        g.vs_current_user = {"id": "admin", "role": "admin"}
        response = app.make_response(generation.admin_scheduled_short_post())

    assert response.status_code == 200
    assert post_conn.calls[0][1] == ["ig-1", "brand-a"]
    assert video_conn.calls[0][1] == ["source-1", "owner", "brand-a"]
    assert len(calls) == 1
    assert calls[0]["clip_filename"] == "latest.mp4"
    assert calls[0]["brand_id"] == "brand-a"


def test_customer_workspace_has_tenant_filtered_scheduled_link():
    template = open(
        "app/video_shorts/templates/shorts_admin_customer_workspace.html",
        encoding="utf-8",
    ).read()

    assert "url_for('video_shorts_bp.admin_scheduled_shorts', brand=customer.brand_id)" in template
    assert ">Scheduled</a>" in template


def test_customer_workspace_has_customer_and_admin_niche_links():
    template = Path(
        "app/video_shorts/templates/shorts_admin_customer_workspace.html",
    ).read_text(encoding="utf-8")

    assert "customer_niche.customer_url" in template
    assert "Your Niche" in template
    assert "customer_niche.access_label" in template
    assert "customer_niche.admin_url" in template
    assert "Niche admin" in template
    assert "No niche" in template


class _ReadOnlyResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _ReadOnlyConnection:
    def execute(self, sql, params=None):
        normalized_sql = " ".join(str(sql).split())
        if normalized_sql.startswith("SELECT 1 FROM shorts_brands"):
            return _ReadOnlyResult([(1,)])
        return _ReadOnlyResult([])

    def close(self):
        pass


def test_customer_calendar_routes_pass_mandatory_tenant_scope(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    captured = []
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadOnlyConnection())
    monkeypatch.setattr(generation, "current_brand_id", lambda: "customer-brand")

    def _load(_conn, **kwargs):
        captured.append(kwargs)
        return []

    monkeypatch.setattr(
        "app.video_shorts.services.admin_scheduled_shorts.load_scheduled_shorts",
        _load,
    )
    monkeypatch.setattr(generation, "render_template", lambda *args, **kwargs: "ok")

    with app.test_request_context("/video_shorts/calendar"):
        g.vs_current_user = {
            "id": "customer",
            "role": "member",
            "time_zone": "America/New_York",
        }
        assert app.make_response(generation.customer_calendar()).status_code == 200

    with app.test_request_context(
        "/video_shorts/calendar/data?start=2026-11-01&end=2026-12-01&platform=youtube"
    ):
        g.vs_current_user = {
            "id": "customer",
            "role": "member",
            "time_zone": "America/New_York",
        }
        response = app.make_response(generation.customer_calendar_data())
        assert response.status_code == 200
        assert response.get_json()["posts"] == []

    assert len(captured) == 2
    assert all(call["owner_user_id"] == "customer" for call in captured)
    assert all(call["brand_id"] == "customer-brand" for call in captured)
    assert all(call["display_tz"].key == "America/New_York" for call in captured)
    assert captured[1]["range_start"].tzinfo.key == "America/New_York"


def test_admin_schedule_route_is_200_for_admin_and_403_for_non_admin(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadOnlyConnection())
    monkeypatch.setattr(
        "app.video_shorts.services.admin_scheduled_shorts.load_scheduled_shorts",
        lambda conn: [],
    )
    monkeypatch.setattr(generation, "render_template", lambda *args, **kwargs: "ok")

    with app.test_request_context("/video_shorts/admin/scheduled-shorts"):
        g.vs_current_user = {"id": "admin", "role": "admin"}
        assert app.make_response(generation.admin_scheduled_shorts()).status_code == 200

    with app.test_request_context("/video_shorts/admin/scheduled-shorts"):
        g.vs_current_user = {"id": "member", "role": "member"}
        with pytest.raises(Forbidden) as error:
            generation.admin_scheduled_shorts()
        assert error.value.code == 403


def test_admin_schedule_data_requires_admin_and_passes_explicit_pt_range(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    captured = {}
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadOnlyConnection())

    def _load(_conn, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(
        "app.video_shorts.services.admin_scheduled_shorts.load_scheduled_shorts",
        _load,
    )

    path = "/video_shorts/admin/scheduled-shorts/data?start=2026-11-30&end=2027-01-04&brand=all&platform=all"
    with app.test_request_context(path):
        g.vs_current_user = {"id": "admin", "role": "admin"}
        response = app.make_response(generation.admin_scheduled_shorts_data())
        assert response.status_code == 200
        assert response.get_json()["posts"] == []

    assert captured["range_start"].tzinfo.key == "America/Los_Angeles"
    assert captured["range_start"].strftime("%Y-%m-%d") == "2026-11-30"
    assert captured["range_end"].strftime("%Y-%m-%d") == "2027-01-04"

    with app.test_request_context(path):
        g.vs_current_user = {"id": "member", "role": "member"}
        with pytest.raises(Forbidden):
            generation.admin_scheduled_shorts_data()


def test_admin_schedule_brand_filter_is_admin_scoped_and_validates_brand(monkeypatch):
    app = Flask(__name__)
    app.secret_key = "test-secret"
    app.register_blueprint(video_shorts_bp)
    checked = []
    monkeypatch.setattr(generation, "get_db_readonly", lambda: _ReadOnlyConnection())
    monkeypatch.setattr(
        "app.video_shorts.services.admin_scheduled_shorts.load_scheduled_shorts",
        lambda conn: [],
    )
    monkeypatch.setattr(generation, "render_template", lambda *args, **kwargs: "ok")
    monkeypatch.setattr(
        generation,
        "_require_admin_operation_scope",
        lambda **kwargs: checked.append(kwargs) or {"brand_id": kwargs["brand_id"]},
    )

    with app.test_request_context("/video_shorts/admin/scheduled-shorts?brand=customer-brand"):
        g.vs_current_user = {"id": "admin", "role": "admin"}
        assert app.make_response(generation.admin_scheduled_shorts()).status_code == 200

    assert checked == []
