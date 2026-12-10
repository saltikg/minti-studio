from pathlib import Path
from io import BytesIO

import duckdb
from flask import Flask, g

from app.video_shorts import video_shorts_bp
from app.video_shorts.services import discovery_email_lookup as lookup


def _app() -> Flask:
    app = Flask(__name__)
    app.secret_key = "discovery-email-lookup-test"

    @app.before_request
    def actor():
        g.vs_current_user = {"id": "admin-1", "role": "admin"}

    app.register_blueprint(video_shorts_bp, url_prefix="/video_shorts")
    return app


def test_lookup_routes_and_tab_are_registered():
    rules = {rule.rule: rule.endpoint for rule in _app().url_map.iter_rules()}
    assert rules["/video_shorts/admin/lead-pipeline/email-lookup/save"] == (
        "video_shorts_bp.admin_discovery_email_lookup_save"
    )
    assert rules["/video_shorts/admin/lead-pipeline/email-lookup/not-found"] == (
        "video_shorts_bp.admin_discovery_email_lookup_not_found"
    )
    assert "/video_shorts/admin/lead-pipeline/email-lookup/list" in rules
    assert "/video_shorts/admin/lead-pipeline/email-lookup/export.csv" in rules
    assert "/video_shorts/admin/lead-pipeline/email-lookup/import/preview" in rules
    assert "/video_shorts/admin/lead-pipeline/email-lookup/import/commit" in rules
    template = Path("app/video_shorts/templates/shorts_admin_discovery_pipeline.html").read_text()
    assert 'data-pipeline-tab="email_lookup"' in template
    assert "Waiting for an email" in template
    assert "Where to look, in order" in template
    assert "Import filled CSV" in template
    assert "YouTube About" in template
    assert "Manual lookup only" in template
    assert "All categories" in template
    assert "email_lookup_dashboard.totals.waiting" in template
    assert "Not found" in template


def test_verified_email_requires_address_and_accepted_state():
    assert lookup._verified("public@example.org", "mx_valid") is True
    assert lookup._verified("public@example.org", "deliverable") is True
    assert lookup._verified("public@example.org", "unknown") is False
    assert lookup._verified("", "mx_valid") is False


def test_pipeline_summary_loads_on_every_tab(monkeypatch):
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return self.rows[0]

    class Connection:
        def execute(self, sql, params=None):
            if "GROUP BY COALESCE(status" in sql:
                return Result([("discovered", 10), ("dismissed", 2)])
            assert "COUNT(*) FILTER" in sql
            return Result([(18_434, 1_357, 1_590, 42, 88)])

    monkeypatch.setattr(
        lookup,
        "table_columns",
        lambda _conn, table: {"id"} if table == "discovery_leads" else set(),
    )
    result = lookup.load_discovery_pipeline_summary(Connection())
    assert result["totals"]["total"] == 18_434
    assert result["totals"]["icp_fit"] == 1_590
    assert result["ready_to_promote"] == 88
    assert result["status_counts"]["dismissed"] == 2


def test_not_found_sets_manual_tag_and_note(monkeypatch):
    class Result:
        @staticmethod
        def fetchone():
            return ("Example Creator",)

    class Connection:
        update = None

        def execute(self, sql, params=None):
            if sql.lstrip().startswith("SELECT"):
                return Result()
            self.update = (sql, params)
            return Result()

    conn = Connection()
    monkeypatch.setattr(lookup, "require_email_lookup_schema", lambda _conn: None)
    assert lookup.mark_lookup_not_found(conn, lead_id="12", note="Checked About") == "Example Creator"
    assert "manual_email_lookup_status='no_email_manual'" in conn.update[0]
    assert conn.update[1] == ["Checked About", "12"]


def test_discovery_category_loads_only_in_scope_waiting_rows():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_categories (id BIGINT, name VARCHAR, status VARCHAR);
        CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, category_id BIGINT);
        CREATE TABLE autopilot_leads (
            id VARCHAR, youtube_channel_id VARCHAR, converted_at TIMESTAMP,
            user_id VARCHAR, creator_email VARCHAR, creator_name VARCHAR
        );
        CREATE TABLE discovery_leads (
            id BIGINT, youtube_channel_id VARCHAR, channel_title VARCHAR,
            subscriber_count BIGINT, creator_email VARCHAR, email_validation VARCHAR,
            icp_fit BOOLEAN, status VARCHAR, is_blocklisted BOOLEAN,
            manual_email_lookup_status VARCHAR, manual_email_lookup_note VARCHAR,
            manual_email_lookup_at TIMESTAMP, channel_description VARCHAR,
            longform_last_60d INTEGER, shorts_last_15d INTEGER,
            sweetspot_score INTEGER, best_source_video_minutes DOUBLE,
            raw_json JSON, category VARCHAR, matched_keyword VARCHAR
        );
        INSERT INTO discovery_categories VALUES (7, 'Midlife Health', 'active');
        INSERT INTO keyword_queue VALUES (1, 'perimenopause sleep', 7);
        INSERT INTO discovery_leads VALUES
          (1, 'UC1', 'Small Creator', 25000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}', 'Midlife Health', ''),
          (2, 'UC2', 'Large Creator', 100000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}', 'Midlife Health', ''),
          (3, 'UC3', 'Already Checked', 12000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           'no_email_manual', NULL, NULL, '', 2, 1, 8, 20, '{}', '', 'perimenopause sleep');
        """
    )
    result = lookup.load_email_lookup(conn, "discovery:7")
    assert result["counters"] == {"emailed": 0, "ready": 0, "waiting": 1, "not_found": 1}
    assert [row["channel_name"] for row in result["rows"]] == ["Small Creator"]
    conn.close()


def test_overview_totals_and_all_rows_are_exact_category_union(monkeypatch):
    categories = [
        {"key": "discovery:1", "label": "Alpha", "group": "Discovery"},
        {"key": "discovery:2", "label": "Beta", "group": "Discovery"},
    ]
    results = {
        "discovery:1": {
            "category": categories[0],
            "counters": {"emailed": 2, "ready": 3, "waiting": 2, "not_found": 5},
            "rows": [
                {"lead_id": "1", "channel_id": "UC1", "channel_name": "One", "subscriber_count": 10, "rank": None},
                {"lead_id": "2", "channel_id": "UC2", "channel_name": "Two", "subscriber_count": 20, "rank": None},
            ],
        },
        "discovery:2": {
            "category": categories[1],
            "counters": {"emailed": 7, "ready": 11, "waiting": 1, "not_found": 13},
            "rows": [
                {"lead_id": "3", "channel_id": "UC3", "channel_name": "Three", "subscriber_count": 30, "rank": None},
            ],
        },
    }

    def fake_load(_conn, category_key, **_kwargs):
        return results[category_key]

    monkeypatch.setattr(lookup, "load_email_lookup", fake_load)
    overview = lookup.load_email_lookup_overview(object(), categories)

    assert overview["totals"] == {"emailed": 9, "ready": 14, "waiting": 3, "not_found": 18}
    assert [row["category"]["label"] for row in overview["rows"]] == ["Alpha", "Beta"]
    assert {(row["category_key"], row["lead_id"]) for row in overview["all_rows"]} == {
        ("discovery:1", "1"),
        ("discovery:1", "2"),
        ("discovery:2", "3"),
    }


def test_dashboard_counts_match_category_states_and_zero_categories_sort_last(monkeypatch):
    categories = [
        {"key": "discovery:1", "label": "Alpha", "group": "Discovery"},
        {"key": "discovery:2", "label": "Beta", "group": "Discovery"},
        {"key": "discovery:3", "label": "Zero", "group": "Discovery"},
    ]
    rows = [
        ("discovery:1", "Alpha", "Discovery", 1, "UC1", "One", 5000, None, None, None, True, "icp_qualified", False, None, "", 3, 0, 80, 20, {}, "", "face_pass"),
        ("discovery:1", "Alpha", "Discovery", 2, "UC2", "Two", 5000, None, None, None, True, "icp_qualified", False, "no_email_manual", "", 3, 0, 70, 20, {}, "", "face_pass"),
        ("discovery:2", "Beta", "Discovery", 3, "UC3", "Three", 5000, None, None, None, True, "icp_qualified", False, None, "", 3, 0, 60, 20, {}, "", "face_pass"),
    ]
    monkeypatch.setattr(lookup, "require_email_lookup_schema", lambda _conn: None)
    monkeypatch.setattr(lookup, "list_email_lookup_categories", lambda _conn: categories)
    monkeypatch.setattr(lookup, "_all_category_membership_rows", lambda _conn: rows)
    monkeypatch.setattr(lookup, "_load_exclusion_context", lambda _conn: {"autopilot_by_channel": {}, "emailed_lead_ids": set(), "declined_emails": set(), "cohort_by_channel": {}})
    monkeypatch.setattr(lookup, "_related_menopause_emailed_channel_ids", lambda _conn: set())
    monkeypatch.setattr(lookup, "table_columns", lambda _conn, _table: set())

    class Result:
        @staticmethod
        def fetchone():
            return (0,)

    class Connection:
        @staticmethod
        def execute(_sql, _params=None):
            return Result()

    dashboard = lookup.load_email_lookup_dashboard(Connection())
    assert dashboard["totals"]["waiting"] == 2
    assert dashboard["totals"]["not_found"] == 1
    assert [row["category"]["label"] for row in dashboard["rows"]] == ["Alpha", "Beta", "Zero"]
    assert [row["counters"]["waiting"] for row in dashboard["rows"]] == [1, 1, 0]


def test_csv_preview_parser_round_trip():
    from app.video_shorts.routes.generation import _parse_email_lookup_csv

    payload = (
        "channel_id,email,source,website,note\n"
        "UC1,creator@example.com,website,https://example.com/contact,Contact page\n"
    ).encode()

    rows = _parse_email_lookup_csv(BytesIO(payload))

    assert rows == [{
        "line": 2,
        "channel_id": "UC1",
        "email": "creator@example.com",
        "source": "website",
        "source_url": "https://example.com/contact",
        "note": "Contact page",
        "errors": [],
    }]


def test_lookup_page_filters_and_subscriber_sort():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_categories (id BIGINT, name VARCHAR, status VARCHAR);
        CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, category_id BIGINT);
        CREATE TABLE autopilot_leads (
            id VARCHAR, youtube_channel_id VARCHAR, converted_at TIMESTAMP,
            user_id VARCHAR, creator_email VARCHAR, creator_name VARCHAR
        );
        CREATE TABLE discovery_leads (
            id BIGINT, youtube_channel_id VARCHAR, channel_url VARCHAR, channel_title VARCHAR,
            subscriber_count BIGINT, creator_email VARCHAR, email_validation VARCHAR,
            icp_fit BOOLEAN, status VARCHAR, is_blocklisted BOOLEAN,
            manual_email_lookup_status VARCHAR, manual_email_lookup_note VARCHAR,
            manual_email_lookup_at TIMESTAMP, channel_description VARCHAR,
            longform_last_60d INTEGER, shorts_last_15d INTEGER,
            sweetspot_score INTEGER, best_source_video_minutes DOUBLE,
            raw_json JSON, category VARCHAR, matched_keyword VARCHAR, website VARCHAR,
            face_check_verdict VARCHAR
        );
        INSERT INTO discovery_categories VALUES (7, 'Health', 'active');
        INSERT INTO discovery_leads VALUES
          (1, 'UC1', '', 'Best', 2000, NULL, NULL, TRUE, 'icp_qualified', FALSE, NULL, NULL, NULL, '', 3, 0, 90, 20, '{}', 'Health', '', '', 'face_pass'),
          (2, 'UC2', '', 'Most subscribers', 5000, NULL, NULL, TRUE, 'icp_qualified', FALSE, NULL, NULL, NULL, '', 3, 0, 50, 20, '{}', 'Health', '', '', 'face_unsure'),
          (3, 'UC3', '', 'Too small', 500, NULL, NULL, TRUE, 'icp_qualified', FALSE, NULL, NULL, NULL, '', 3, 0, 40, 20, '{}', 'Health', '', '', 'face_pass'),
          (4, 'UC4', '', 'Not active', 3000, NULL, NULL, TRUE, 'icp_qualified', FALSE, NULL, NULL, NULL, '', 1, 0, 30, 20, '{}', 'Health', '', '', 'face_pass');
        """
    )

    filtered = lookup.load_email_lookup_page(conn, "discovery:7")
    unfiltered = lookup.load_email_lookup_page(
        conn, "discovery:7", talks_to_camera=False,
        min_subscribers=False, active_longform=False, sort_by="subscribers",
    )

    assert [row["channel_name"] for row in filtered["rows"]] == ["Best"]
    assert unfiltered["total"] == 4
    assert [row["channel_name"] for row in unfiltered["rows"]] == [
        "Most subscribers", "Not active", "Best", "Too small",
    ]
    conn.close()


def test_niche_category_accepts_text_in_niche_flags():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE niches (id BIGINT, slug VARCHAR, name VARCHAR, status VARCHAR);
        CREATE TABLE niche_channels (
            niche_id BIGINT, youtube_channel_id VARCHAR, snapshot_date DATE,
            subscriber_count BIGINT, title VARCHAR, in_niche VARCHAR,
            admin_exclude BOOLEAN
        );
        CREATE TABLE autopilot_leads (
            id VARCHAR, youtube_channel_id VARCHAR, converted_at TIMESTAMP,
            user_id VARCHAR, creator_email VARCHAR, creator_name VARCHAR
        );
        CREATE TABLE discovery_leads (
            id BIGINT, youtube_channel_id VARCHAR, channel_title VARCHAR,
            subscriber_count BIGINT, creator_email VARCHAR, email_validation VARCHAR,
            icp_fit BOOLEAN, status VARCHAR, is_blocklisted BOOLEAN,
            manual_email_lookup_status VARCHAR, manual_email_lookup_note VARCHAR,
            manual_email_lookup_at TIMESTAMP, channel_description VARCHAR,
            longform_last_60d INTEGER, shorts_last_15d INTEGER,
            sweetspot_score INTEGER, best_source_video_minutes DOUBLE,
            raw_json JSON
        );
        INSERT INTO niches VALUES (1, 'health', 'Health', 'active');
        INSERT INTO niche_channels VALUES
          (1, 'UC_YES', '2026-12-09', 25000, 'Included', 'yes', FALSE),
          (1, 'UC_NO', '2026-12-09', 15000, 'Excluded', 'no', FALSE);
        INSERT INTO discovery_leads VALUES
          (1, 'UC_YES', 'Included', 25000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}'),
          (2, 'UC_NO', 'Excluded', 15000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}');
        """
    )

    result = lookup.load_email_lookup(conn, "niche:health")

    assert result["counters"]["waiting"] == 1
    assert [row["channel_id"] for row in result["rows"]] == ["UC_YES"]
    conn.close()


def test_menopause_discovery_category_requires_kept_primary_focus():
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_categories (id BIGINT, name VARCHAR, status VARCHAR);
        CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, category_id BIGINT);
        CREATE TABLE autopilot_leads (
            id VARCHAR, youtube_channel_id VARCHAR, converted_at TIMESTAMP,
            user_id VARCHAR, creator_email VARCHAR, creator_name VARCHAR
        );
        CREATE TABLE discovery_leads (
            id BIGINT, youtube_channel_id VARCHAR, channel_title VARCHAR,
            subscriber_count BIGINT, creator_email VARCHAR, email_validation VARCHAR,
            icp_fit BOOLEAN, status VARCHAR, is_blocklisted BOOLEAN,
            manual_email_lookup_status VARCHAR, manual_email_lookup_note VARCHAR,
            manual_email_lookup_at TIMESTAMP, channel_description VARCHAR,
            longform_last_60d INTEGER, shorts_last_15d INTEGER,
            sweetspot_score INTEGER, best_source_video_minutes DOUBLE,
            raw_json JSON, category VARCHAR, matched_keyword VARCHAR,
            category_topic_status VARCHAR, primary_focus VARCHAR,
            category_topic_admin_override BOOLEAN
        );
        INSERT INTO discovery_categories VALUES
          (7, 'Women''s Hormones & Midlife Health', 'active');
        INSERT INTO keyword_queue VALUES (1, 'menopause sleep', 7);
        INSERT INTO discovery_leads VALUES
          (1, 'UC1', 'Hormone Educator', 25000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}', 'Women''s Hormones & Midlife Health',
           'menopause sleep', 'kept', 'hormones_midlife_health', FALSE),
          (2, 'UC2', 'Workout Channel', 12000, NULL, NULL, TRUE, 'icp_qualified', FALSE,
           NULL, NULL, NULL, '', 2, 1, 8, 20, '{}', '',
           'menopause sleep', 'off_topic', 'fitness_training', FALSE);
        """
    )
    result = lookup.load_email_lookup(conn, "discovery:7")
    assert [row["channel_name"] for row in result["rows"]] == ["Hormone Educator"]
    assert result["counters"]["waiting"] == 1
    assert result["counters"]["emailed_target"] == 200
    conn.close()


def test_menopause_emailed_counter_uses_deduped_related_sources(monkeypatch):
    monkeypatch.setattr(
        lookup,
        "_related_menopause_emailed_channel_ids",
        lambda _conn: {"UC1", "UC2", "UC3"},
    )
    conn = duckdb.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE discovery_categories (id BIGINT, name VARCHAR, status VARCHAR);
        CREATE TABLE keyword_queue (id BIGINT, keyword VARCHAR, category_id BIGINT);
        CREATE TABLE autopilot_leads (
            id VARCHAR, youtube_channel_id VARCHAR, converted_at TIMESTAMP,
            user_id VARCHAR, creator_email VARCHAR, creator_name VARCHAR
        );
        CREATE TABLE discovery_leads (
            id BIGINT, youtube_channel_id VARCHAR, channel_title VARCHAR,
            subscriber_count BIGINT, creator_email VARCHAR, email_validation VARCHAR,
            icp_fit BOOLEAN, status VARCHAR, is_blocklisted BOOLEAN,
            manual_email_lookup_status VARCHAR, manual_email_lookup_note VARCHAR,
            manual_email_lookup_at TIMESTAMP, channel_description VARCHAR,
            longform_last_60d INTEGER, shorts_last_15d INTEGER,
            sweetspot_score INTEGER, best_source_video_minutes DOUBLE,
            raw_json JSON, category VARCHAR, matched_keyword VARCHAR,
            category_topic_status VARCHAR, primary_focus VARCHAR,
            category_topic_admin_override BOOLEAN
        );
        INSERT INTO discovery_categories VALUES
          (7, 'Women''s Hormones & Midlife Health', 'active');
        """
    )
    result = lookup.load_email_lookup(conn, "discovery:7")
    assert result["counters"]["emailed"] == 3
    assert result["counters"]["emailed_target"] == 200
    conn.close()
