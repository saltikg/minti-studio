from __future__ import annotations

import duckdb
import pytest
import requests

from app.video_shorts.services import discovery_hunter


def test_platform_domains_are_skipped() -> None:
    assert discovery_hunter.normalize_real_website("https://linktr.ee/a-doctor") == ""
    assert discovery_hunter.normalize_real_website("https://www.instagram.com/a-doctor") == ""
    assert discovery_hunter.normalize_real_website("https://payhip.com/a-doctor") == ""
    assert discovery_hunter.normalize_real_website("https://maikasteinborn.com/contact") == "https://maikasteinborn.com/contact"


def test_all_non_company_domains_are_skipped() -> None:
    blocked = [
        "linkedin.com", "buymeacoffee.com", "ko-fi.com", "a.co", "amzn.to",
        "pin.it", "bit.ly", "tinyurl.com", "linktr.ee", "beacons.ai", "stan.store",
        "docs.google.com", "drive.google.com", "forms.google.com", "youtube.com",
        "youtu.be", "instagram.com", "facebook.com", "tiktok.com", "x.com",
        "twitter.com", "patreon.com",
    ]
    for domain in blocked:
        assert discovery_hunter.normalize_real_website(f"https://{domain}/creator") == ""


def test_hunter_429_uses_retry_after_then_exponential_backoff(monkeypatch) -> None:
    class Response:
        def __init__(self, status_code, headers=None, payload=None):
            self.status_code = status_code
            self.headers = headers or {}
            self._payload = payload or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    class Session:
        def __init__(self):
            self.responses = [
                Response(429, {"Retry-After": "7"}),
                Response(429),
                Response(200, {"X-Credits-Used": "1"}, {"data": {"emails": []}}),
            ]

        def get(self, *_args, **_kwargs):
            return self.responses.pop(0)

    sleeps = []
    monkeypatch.setattr(discovery_hunter, "HUNTER_MIN_CALL_INTERVAL_SECONDS", 0)
    payload, credits = discovery_hunter._call_hunter_domain_search(
        "creator.example", session=Session(), sleep=sleeps.append
    )

    assert sleeps == [7.0, 4.0]
    assert payload == {"data": {"emails": []}}
    assert credits == 1.0


def test_hunter_persistent_429_remains_an_error(monkeypatch) -> None:
    class Response:
        status_code = 429
        headers = {}

        def raise_for_status(self):
            raise requests.HTTPError("HTTP 429")

    class Session:
        def get(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(discovery_hunter, "HUNTER_MIN_CALL_INTERVAL_SECONDS", 0)
    with pytest.raises(requests.HTTPError):
        discovery_hunter._call_hunter_domain_search(
            "creator.example", session=Session(), sleep=lambda _seconds: None
        )


def test_email_selection_prefers_personal_and_rejects_service_addresses() -> None:
    selected = discovery_hunter.select_hunter_email(
        [
            {"value": "support@creator.example", "type": "generic", "confidence": 100},
            {"value": "info@creator.example", "type": "generic", "confidence": 99},
            {
                "value": "maika@creator.example",
                "type": "personal",
                "first_name": "Maika",
                "last_name": "Steinborn",
                "confidence": 83,
                "verification": {"status": "valid"},
            },
            {"value": "noreply@creator.example", "type": "personal", "confidence": 100},
        ],
        creator_name="Dr. Maika Steinborn",
        channel_title="Dr. Maika Steinborn",
    )

    assert selected is not None
    assert selected["email"] == "maika@creator.example"
    assert selected["accepted"] is True


def test_email_selection_keeps_unverified_personal_for_manual_review() -> None:
    selected = discovery_hunter.select_hunter_email(
        [
            {"value": "hello@creator.example", "type": "generic", "confidence": 95},
            {
                "value": "kate@creator.example",
                "type": "personal",
                "first_name": "Kate",
                "confidence": 65,
                "verification": {"status": "unknown"},
            },
        ],
        creator_name="Kate Northrup",
    )

    assert selected is not None
    assert selected["email"] == "kate@creator.example"
    assert selected["accepted"] is False


def test_monthly_credit_guard_counts_each_reserved_call(monkeypatch) -> None:
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE discovery_leads (id BIGINT PRIMARY KEY)")
    monkeypatch.setattr(discovery_hunter, "HUNTER_MONTHLY_CREDIT_LIMIT", 2)

    first = discovery_hunter._reserve_hunter_credit(conn, lead_id=1, domain="one.example")
    second = discovery_hunter._reserve_hunter_credit(conn, lead_id=2, domain="two.example")
    assert first
    assert second
    discovery_hunter._finish_hunter_usage(
        conn, first, status="not_found", credits_used=0
    )
    discovery_hunter._finish_hunter_usage(
        conn, second, status="found_verified", credits_used=1
    )

    third = discovery_hunter._reserve_hunter_credit(
        conn, lead_id=3, domain="three.example"
    )
    assert third
    discovery_hunter._finish_hunter_usage(
        conn, third, status="found_verified", credits_used=1
    )
    assert discovery_hunter._reserve_hunter_credit(
        conn, lead_id=4, domain="four.example"
    ) is None
    usage = discovery_hunter.hunter_usage_status(conn)
    assert usage["calls"] == 3
    assert usage["credits_used"] == 2
    assert usage["credits_guarded"] == 2
    assert usage["limit_reached"] is True


def test_pending_call_reserves_one_credit(monkeypatch) -> None:
    conn = duckdb.connect(":memory:")
    conn.execute("CREATE TABLE discovery_leads (id BIGINT PRIMARY KEY)")
    monkeypatch.setattr(discovery_hunter, "HUNTER_MONTHLY_CREDIT_LIMIT", 1)

    assert discovery_hunter._reserve_hunter_credit(
        conn, lead_id=1, domain="one.example"
    )
    usage = discovery_hunter.hunter_usage_status(conn)
    assert usage["credits_used"] == 0
    assert usage["credits_reserved"] == 1
    assert usage["credits_guarded"] == 1
    assert usage["limit_reached"] is True


def test_postgres_schema_uses_double_precision(monkeypatch) -> None:
    class Connection:
        backend_name = "postgres"

        def __init__(self) -> None:
            self.statements: list[str] = []

        def execute(self, sql: str, _params=None):
            self.statements.append(sql)
            return self

    columns = {
        "hunter_attempted_at",
        "hunter_status",
        "hunter_candidate_email",
        "hunter_confidence",
        "hunter_verification",
        "hunter_source_url",
    }
    monkeypatch.setattr(
        discovery_hunter,
        "table_columns",
        lambda _conn, table: columns if table == "discovery_leads" else set(),
    )
    conn = Connection()
    discovery_hunter.ensure_hunter_schema(conn)

    create_sql = next(sql for sql in conn.statements if "CREATE TABLE" in sql)
    assert "DOUBLE PRECISION" in create_sql
