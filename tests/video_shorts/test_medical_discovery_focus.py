from flask import Flask

from app.video_shorts.routes.api import (
    _filter_medical_category_keyword_items,
    _has_clinical_credential,
    _load_queue_keywords,
)


def test_clinician_credentials_detected_without_making_it_an_icp_gate():
    assert _has_clinical_credential("Dr. Jane Smith", "Women's health physician") is True
    assert _has_clinical_credential("Back Pain Clinic", "Hosted by Alex Doe, DPT") is True
    assert _has_clinical_credential("Healthy Living", "General wellness education") is False


def test_clinician_matcher_avoids_short_token_and_doctor_false_positives():
    for text in ("how to do it", "Part 2", "learn", "Doctor Who"):
        assert _has_clinical_credential(text) is False


def test_clinician_matcher_accepts_case_sensitive_credentials_and_dr_title():
    assert _has_clinical_credential("Jane Smith, MD") is True
    assert _has_clinical_credential("Dr. Shelley Meyer") is True
    assert _has_clinical_credential("Mark Lee DPT") is True
    assert _has_clinical_credential("Things I do") is False
    assert _has_clinical_credential("part two pt") is False


def test_clinician_matcher_accepts_full_role_words_without_substring_false_positives():
    assert _has_clinical_credential("Nurse Jen") is True
    assert _has_clinical_credential("Nourish with Melanie", "Registered Dietitian helping families") is True
    assert _has_clinical_credential("nursery decor") is False


def test_medical_hard_filter_rejects_off_focus_blocked_and_long_queries():
    app = Flask(__name__)
    with app.app_context():
        kept, rejected = _filter_medical_category_keyword_items(
            [
                {"category": "Cardiology & heart health", "keyword": "AFib symptoms and treatment"},
                {"category": "Personal Home Gardening", "keyword": "easy garden soil tips"},
                {"category": "Sleep medicine", "keyword": "why I cannot sleep well every single night"},
                {"category": "Dropped Specialty", "keyword": "doctor explains chronic symptoms"},
            ],
            blocked_categories=["Dropped Specialty"],
        )
    assert kept == [{"category": "Cardiology & heart health", "keyword": "AFib symptoms and treatment"}]
    assert {item["reason"] for item in rejected} == {
        "off_focus:gardening",
        "keyword_word_count:8",
        "blocked_category_status",
    }


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _QueueConn:
    def __init__(self, rows):
        self.rows = rows
        self.sql = ""
        self.params = []

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params or []
        return _Rows(self.rows)


def test_queue_selects_manual_keywords_by_priority_then_oldest(monkeypatch):
    monkeypatch.setattr(
        "app.video_shorts.routes.api.table_columns",
        lambda _conn, _table: {"category_id"},
    )
    rows = [
        (1, "oldest manual", 10, "Heart", "manual"),
        (2, "next manual", 10, "Heart", "manual"),
        (3, "third manual", 20, "Sleep", "manual"),
    ]
    conn = _QueueConn(rows)
    picked = _load_queue_keywords(conn, 3)
    assert [item["id"] for item in picked] == [1, 2, 3]
    assert [item["source"] for item in picked] == ["manual", "manual", "manual"]
    assert "q.source = 'manual'" in conn.sql
    assert "ORDER BY q.priority DESC, q.created_at ASC, q.id ASC" in conn.sql
    assert conn.params == [3]


def test_queue_selection_uses_limit_without_category_reordering(monkeypatch):
    monkeypatch.setattr(
        "app.video_shorts.routes.api.table_columns",
        lambda _conn, _table: {"category_id"},
    )
    rows = [
        (1, "heart query one", 10, "Heart", "manual"),
        (2, "heart query two", 10, "Heart", "manual"),
    ]
    picked = _load_queue_keywords(_QueueConn(rows), 2)
    assert [item["id"] for item in picked] == [1, 2]
