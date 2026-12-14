from __future__ import annotations

import json
import re
from datetime import date, datetime

from flask import Flask

from app.video_shorts import video_shorts_bp
from app.video_shorts.routes import blog as blog_routes
from app.video_shorts.services import blog_articles, blog_notifications
from scripts import blog_pipeline


SELECT_NAMES = (
    "id",
    "title",
    "primary_keyword",
    "category",
    "intent",
    "brief",
    "source_type",
    "source_name",
    "source_url",
    "source_title",
    "fit_score",
    "judge_reason",
    "source_summary",
    "fit_breakdown",
    "adapted_from",
    "cluster_slug",
)


class _Result:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class _TopicConnection:
    def __init__(self, *, semrush_row=None, fallback_row=None):
        self.semush_row = semrush_row
        self.fallback_row = fallback_row
        self.description = [(name,) for name in SELECT_NAMES]
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        normalized = " ".join(str(sql).split())
        self.sql.append(normalized)
        if "source_type = 'semrush'" in normalized:
            return _Result(self.semush_row)
        if "INTERVAL '45 days'" in normalized:
            return _Result(self.fallback_row)
        if normalized.startswith("UPDATE blog_topics"):
            return _Result()
        raise AssertionError(f"Unexpected SQL: {normalized}")

    def rollback(self):
        return None

    def close(self):
        return None


def _topic_row(topic_id: int, *, source_type: str, keyword: str):
    return (
        topic_id,
        f"Title for {keyword}",
        keyword,
        "craft",
        "informational",
        "Brief",
        source_type,
        "Semrush" if source_type == "semrush" else "Scout",
        None,
        None,
        95,
        None,
        None,
        None,
        None,
        "general",
    )


def test_pop_topic_prioritizes_semrush_without_age_cutoff(monkeypatch):
    conn = _TopicConnection(semrush_row=_topic_row(11, source_type="semrush", keyword="youtube shorts ideas"))
    monkeypatch.setattr(blog_pipeline, "table_columns", lambda conn, table: set(SELECT_NAMES))

    topic = blog_pipeline._pop_topic(conn, None, dry_run=True)

    assert topic["id"] == 11
    assert topic["source_type"] == "semrush"
    semrush_sql = next(sql for sql in conn.sql if "source_type = 'semrush'" in sql)
    assert "45 days" not in semrush_sql
    assert "fit_score DESC NULLS LAST, created_at ASC" in semrush_sql


def test_pop_topic_does_not_fall_back_to_non_semrush_topics(monkeypatch):
    fallback = _topic_row(22, source_type="cluster_scout", keyword="youtube shorts workflow")
    conn = _TopicConnection(fallback_row=fallback)
    monkeypatch.setattr(blog_pipeline, "table_columns", lambda conn, table: set(SELECT_NAMES))

    topic = blog_pipeline._pop_topic(conn, None, dry_run=True)

    assert topic is None
    assert len(conn.sql) == 1
    assert "source_type = 'semrush'" in conn.sql[0]
    assert "INTERVAL '45 days'" not in conn.sql[0]


def test_requested_topic_must_also_be_queued_semrush(monkeypatch):
    conn = _TopicConnection()
    monkeypatch.setattr(blog_pipeline, "table_columns", lambda conn, table: set(SELECT_NAMES))

    assert blog_pipeline._pop_topic(conn, 22, dry_run=True) is None
    assert "id = ?" in conn.sql[0]
    assert "status = 'queued'" in conn.sql[0]
    assert "source_type = 'semrush'" in conn.sql[0]


def test_empty_semrush_pool_sends_one_daily_notice_and_writes_no_article(monkeypatch, tmp_path):
    sent: list[dict[str, str]] = []
    monkeypatch.setattr(blog_pipeline, "table_columns", lambda conn, table: set(SELECT_NAMES))
    monkeypatch.setattr(blog_pipeline, "get_db", lambda: _TopicConnection())
    monkeypatch.setattr(blog_pipeline, "BLOG_EMPTY_POOL_NOTICE_DIR", tmp_path)
    monkeypatch.setattr(blog_pipeline, "_pacific_today", lambda: date(2026, 12, 7))
    monkeypatch.setattr(
        blog_pipeline,
        "send_blog_keyword_pool_empty_notification",
        lambda **kwargs: sent.append(kwargs) or {"status": "accepted", "message_id": "notice-1"},
    )
    monkeypatch.setattr(
        blog_pipeline,
        "_stable_prefix",
        lambda: (_ for _ in ()).throw(AssertionError("writer path must not run")),
    )

    first = blog_pipeline.run_pipeline()
    second = blog_pipeline.run_pipeline()

    assert first["status"] == second["status"] == "no_topic"
    assert first["notification"]["status"] == "done"
    assert second["notification"] == {"status": "skipped", "notes": "already notified today"}
    assert sent == [{"date_text": "2026-12-07", "to_email": blog_pipeline.BLOG_NOTIFY_EMAIL}]


def test_empty_pool_notice_uses_exact_subject_and_body(monkeypatch):
    sent = {}
    monkeypatch.setattr(
        blog_notifications,
        "send_zoho_email",
        lambda **kwargs: sent.update(kwargs) or {"message_id": "notice-1"},
    )

    blog_notifications.send_blog_keyword_pool_empty_notification(
        date_text="2026-12-07", to_email="owner@example.com"
    )

    assert sent == {
        "to_email": "owner@example.com",
        "subject": "[Minti Blog] Keyword pool empty — no post today",
        "text": "2026-12-07\nAdd new Semrush keywords to the pool.",
    }


def test_keyword_and_faq_validation_is_deterministic():
    topic = {"primary_keyword": "youtube shorts ideas"}
    valid = {
        "title": "YouTube Shorts Ideas for Educators",
        "meta_title": "YouTube Shorts Ideas for Experts",
        "meta_description": "Use these YouTube Shorts ideas to find clips in videos.",
        "faq": [
            {"question": "What are good YouTube Shorts ideas?", "answer": "Start with one useful answer."},
            {"question": "Can I reuse a lesson?", "answer": "Yes."},
            {"question": "Should each Short cover one point?", "answer": "Yes."},
        ],
    }
    assert blog_pipeline._keyword_faq_issues(valid, topic) == []

    invalid = {**valid, "meta_description": "Find clips in videos.", "faq": valid["faq"][:2]}
    issues = blog_pipeline._keyword_faq_issues(invalid, topic)
    assert any("meta description" in issue for issue in issues)
    assert "faq must contain at least 3 question/answer items" in issues


def test_writer_prompt_requires_structured_keyword_faq_and_sourced_numbers():
    prompt = blog_pipeline._writer_prompt()
    assert "meta_title, and meta_description" in prompt
    assert "faq as 3-5 objects" in prompt
    assert "Do not add an FAQ heading" in prompt
    assert "Never invent a statistic or numeric claim" in prompt


def _article(*, faq=None):
    published_at = datetime(2026, 12, 3, 8, 0, 0)
    return {
        "id": 1,
        "title": "Existing Article",
        "slug": "existing-article",
        "summary": "Existing summary.",
        "content": "## Existing section\n\nExisting copy.",
        "cover_image_url": "",
        "meta_title": "Existing Article",
        "meta_description": "Existing summary.",
        "author_name": "Minti Studio Team",
        "reading_time": 3,
        "view_count": 0,
        "published_at": published_at,
        "content_updated_at": published_at,
        "updated_at": published_at,
        "status": "published",
        "faq": faq or [],
    }


def _app_for_article(monkeypatch, article):
    monkeypatch.setattr(blog_routes, "ensure_default_blog_articles_seeded", lambda: None)
    monkeypatch.setattr(blog_routes, "get_published_blog_article_by_slug", lambda slug: dict(article))
    monkeypatch.setattr(blog_routes, "increment_blog_article_view_count", lambda article_id: None)
    monkeypatch.setattr(blog_routes, "list_published_blog_articles", lambda limit=None: [])
    app = Flask(__name__)
    app.config.update(TESTING=True, BASE_URL="https://mintistudio.com", SECRET_KEY="test-secret")
    app.register_blueprint(video_shorts_bp)
    return app


def test_existing_article_without_faq_renders_unchanged(monkeypatch):
    response = _app_for_article(monkeypatch, _article()).test_client().get(
        "/video_shorts/blog/existing-article/"
    )
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Existing copy." in html
    assert '"@type":"FAQPage"' not in html
    assert 'id="blog-faq-title"' not in html


def test_article_faq_renders_section_and_valid_json_ld(monkeypatch):
    faq = [
        {"question": "What are YouTube Shorts ideas?", "answer": "Useful moments from long videos."},
        {"question": "Can educators use them?", "answer": "Yes."},
        {"question": "Can coaches use them?", "answer": "Yes."},
    ]
    response = _app_for_article(monkeypatch, _article(faq=faq)).test_client().get(
        "/video_shorts/blog/existing-article/"
    )
    html = response.get_data(as_text=True)
    payload = json.loads(blog_routes._faq_json_ld({"faq": faq}))
    assert response.status_code == 200
    assert '<h2 id="blog-faq-title">FAQ</h2>' in html
    assert '"@type":"FAQPage"' in html
    assert payload["@type"] == "FAQPage"
    assert len(payload["mainEntity"]) == 3


def test_article_renders_all_stored_faq_items_and_matching_json_ld(monkeypatch):
    faq = [
        {"question": f"Question {number}?", "answer": f"Answer {number}."}
        for number in range(1, 7)
    ]
    published_at = datetime(2026, 12, 14, 8, 0, 0)
    row = (
        6929,
        "YouTube Shorts Aspect Ratio",
        "youtube-shorts-aspect-ratio",
        "Summary.",
        "## Article\n\nCopy.",
        "",
        "YouTube Shorts Aspect Ratio",
        "Description.",
        "Minti Studio Team",
        2,
        0,
        published_at,
        published_at,
        published_at,
        published_at,
        "published",
        "pipeline",
        "6929",
        json.dumps(faq),
    )
    article = blog_articles._row_to_article(row)
    response = _app_for_article(monkeypatch, article).test_client().get(
        "/video_shorts/blog/youtube-shorts-aspect-ratio/"
    )
    html = response.get_data(as_text=True)
    json_ld_blocks = re.findall(
        r'<script type="application/ld\+json">(.*?)</script>',
        html,
        flags=re.DOTALL,
    )
    faq_schema = next(
        payload
        for payload in map(json.loads, json_ld_blocks)
        if payload.get("@type") == "FAQPage"
    )
    visible_questions = re.findall(r"<h3>(Question \d+\?)</h3>", html)
    schema_questions = [item["name"] for item in faq_schema["mainEntity"]]

    assert len(article["faq"]) == 6
    assert visible_questions == [item["question"] for item in faq]
    assert schema_questions == visible_questions
